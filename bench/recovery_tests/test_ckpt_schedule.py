"""Checkpoint scheduling (``ckpt_schedule.py``), its simulation (``ckpt_sim.py``) and the controller wiring."""

import pytest

from arcade_bench.recovery.ckpt_schedule import CheckpointScheduler, Request, Weights
from arcade_bench.recovery.ckpt_sim import FLEETS, Profile, simulate


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def sched(policy="priority", budget=0.1, burst_s=1.0, **kw):
    clock = Clock()
    return CheckpointScheduler(policy, budget=budget, burst_s=burst_s, clock=clock, **kw), clock


# ---- the scheduler ---------------------------------------------------------------------------------
def req(agent, tokens=1000, seconds=5.0, step_s=5.0, cost_s=0.1, since=0.0, seq=1):
    return Request(agent, tokens, seconds, step_s, cost_s, since, seq)


def test_nothing_unsaved_is_never_scheduled():
    s, _ = sched()
    assert not s.offer("A", 0, 0)


def test_required_checkpoints_are_charged_and_block_scheduled_ones_until_the_budget_refills():
    s, clock = sched(budget=0.1, burst_s=1.0)
    s.charge("A", 1.5, required=True)  # the bucket is now at -0.5, and A's snapshots are estimated at 1.5 s
    assert not s.offer("A", 1000, 5)
    clock.t = 5.0  # back to 0
    assert not s.offer("A", 1000, 5)
    clock.t = 20.0  # full (capped at the burst); nobody ranks above A, so its dear snapshot may go
    assert s.offer("A", 1000, 5)


def test_more_unsaved_work_longer_steps_and_cheaper_snapshots_rank_first():
    s, _ = sched()
    assert s.rank(req("A", tokens=5000), 0.0) > s.rank(req("B", tokens=100), 0.0)
    assert s.rank(req("A", step_s=10.0), 0.0) > s.rank(req("B", step_s=2.0), 0.0)
    assert s.rank(req("A", cost_s=0.05), 0.0) > s.rank(req("B", cost_s=0.5), 0.0)


def test_waiting_raises_priority_so_an_old_small_request_overtakes_a_new_large_one():
    s, _ = sched(weights=Weights(tokens_per_s=0, aging_s=10))
    old, new = req("A", tokens=100, since=0.0), req("B", tokens=300, since=100.0, seq=2)
    assert s.rank(old, 100.0) > s.rank(new, 100.0)  # 100 x 11 > 300 x 1
    assert s.rank(req("A", tokens=100), 0.0) < s.rank(req("B", tokens=300, seq=2), 0.0)


def test_fifo_ranks_by_arrival_and_most_unsaved_ignores_cost_step_length_and_waiting():
    f, _ = sched("fifo")
    assert f.rank(req("A", tokens=1, since=0.0), 50) > f.rank(req("B", tokens=9999, since=10.0, seq=2), 50)
    m, _ = sched("most_unsaved")
    assert m.rank(req("A", tokens=100, cost_s=0.01, step_s=30), 500) < \
        m.rank(req("B", tokens=200, cost_s=5.0, step_s=1, since=499.0, seq=2), 500)


def test_a_lower_ranked_agent_waits_while_the_budget_covers_only_the_higher_one():
    s, clock = sched(budget=0.01, burst_s=0.15)
    for a in "AB":
        s.charge(a, 0.1, required=True)  # both estimated at 0.1 s; the bucket is at -0.05
    clock.t = 14.0  # bucket at 0.09: not enough for anyone
    assert not s.offer("B", 5000, 10)  # B is pending, and ranks high
    clock.t = 15.0  # bucket at 0.10
    assert not s.offer("A", 100, 1)  # A would need its 0.1 plus the 0.1 reserved for B
    assert s.offer("B", 5000, 10)  # B, at its next boundary, gets it
    s.charge("B", 0.1, required=False)
    clock.t = 25.0
    assert s.offer("A", 100, 1)  # then A


def test_required_checkpoint_and_withdraw_clear_a_pending_request():
    s, _ = sched(budget=0.001, burst_s=0.05)
    s.charge("A", 0.1, required=True)
    assert not s.offer("A", 100, 1) and "A" in s._pending
    s.charge("A", 0.1, required=True)
    assert "A" not in s._pending
    s.offer("A", 100, 1)
    s.withdraw("A")
    assert "A" not in s._pending


def test_unknown_policy_and_bad_budget_are_rejected():
    with pytest.raises(ValueError):
        CheckpointScheduler("lifo")
    with pytest.raises(ValueError):
        CheckpointScheduler("priority", budget=0)


# ---- the simulation --------------------------------------------------------------------------------
def test_snapshot_time_stays_within_the_budget():
    fleet = FLEETS["diamond"][1]
    for policy in ("priority", "fifo", "most_unsaved"):
        r = simulate(fleet, policy, budget=0.05, horizon_s=3600, seed=1)
        assert r["overhead"] <= 0.05 + 1.0 / 3600 + 1e-3  # the budget plus the initial burst


def test_simulation_is_deterministic_and_every_step_saves_every_step():
    fleet = FLEETS["diamond"][1]
    assert simulate(fleet, "priority", budget=0.05, seed=3) == simulate(fleet, "priority", budget=0.05, seed=3)
    every = simulate(fleet, "every_step", seed=3)
    assert every["expected_loss_tokens"] == 0  # the step in flight is left out
    assert all(x["scheduled"] + x["required"] == x["steps"] for x in every["agents"].values())


@pytest.mark.parametrize("budget", [0.03, 0.05])
def test_priority_loses_less_than_fifo_on_unequal_agents_and_ties_on_equal_ones(budget):
    def loss(name, policy, seeds=5):
        return sum(simulate(FLEETS[name][1], policy, budget=budget, seed=s)["expected_loss_tokens"]
                   for s in range(seeds))
    assert loss("diamond", "priority") < 0.95 * loss("diamond", "fifo")
    assert loss("big_workspace", "priority") < 0.7 * loss("big_workspace", "fifo")
    assert abs(loss("uniform", "priority") - loss("uniform", "fifo")) < 0.05 * loss("uniform", "fifo")


def test_aging_bounds_how_long_an_agent_with_a_dear_snapshot_goes_unsaved():
    # B's work is cheap and its snapshot dear, so it ranks low; it never shares, so only scheduling saves it.
    fleet = [Profile("A", 3.0, 3000, 0.05, 0), Profile("B", 3.0, 300, 0.5, 0)]
    aged = simulate(fleet, "priority", budget=0.02, seed=0)  # a tight budget: A alone could use most of it
    no_aging = simulate(fleet, "priority", budget=0.02, seed=0, weights=Weights(aging_s=1e12))
    assert aged["agents"]["B"]["scheduled"] > 0
    assert aged["agents"]["B"]["worst_tokens"] < no_aging["agents"]["B"]["worst_tokens"]


# ---- in the harness --------------------------------------------------------------------------------
TOKENS = {"A": 500, "B": 2000, "C": 2000, "D": 8000}


@pytest.mark.testbed
@pytest.mark.parametrize("policy", ["priority", "fifo"])
def test_budgeted_checkpoints_keep_required_ones_and_recover_a_crash_without_cascading(tmp_path, policy):
    from arcade_bench.recovery.run_arcade import run_arcade

    every = run_arcade(scripted="T5", run_dir=tmp_path / "every", scripted_tokens=TOKENS)
    r = run_arcade(scripted="T5", run_dir=tmp_path / policy, checkpoint_policy=policy, checkpoint_budget=0.02,
                   scripted_tokens=TOKENS)
    assert r["pass"] and r["recovery"]["checkpoint_policy"] == policy
    sched = r["recovery"]["checkpoint_schedule"]
    assert sched["policy"] == policy and sched["deferrals"] > 0
    for a, rec in r["agents"].items():
        by = rec["recovery"]["checkpoints_by_reason"]
        assert by.get("init") == 1
        assert by.get("post-publish", 0) == rec["recovery"]["publishes"]  # required: never skipped
    steps = sum(rec["recovery"]["checkpoints_by_reason"].get("step", 0) for rec in r["agents"].values())
    every_steps = sum(rec["recovery"]["checkpoints_by_reason"].get("step", 0) for rec in every["agents"].values())
    assert steps < every_steps
    # Unsaved work: one step's tokens at most when every step is saved; more once checkpoints are deferred.
    for a, rec in every["agents"].items():
        u = rec["recovery"]["unsaved"]
        assert 0 <= u["mean_tokens"] <= u["max_tokens"] <= TOKENS[a] and u["active_s"] > 0
    assert any(rec["recovery"]["unsaved"]["max_tokens"] > TOKENS[a] for a, rec in r["agents"].items())
    def mean(run):
        return sum(rec["recovery"]["unsaved"]["mean_tokens"] for rec in run["agents"].values())
    assert mean(r) > mean(every)
    # A's crash after it published restores A only, to a checkpoint after that publish.
    crash = [p for p in r["recovery"]["plans"] if p["fault"]["kind"] == "crash"]
    assert crash and all(set(p["targets"]) == {"A"} for p in crash)
    assert not any(p.get("blocked") for p in crash)


@pytest.mark.testbed
def test_scheduled_run_resumes_after_the_process_dies(tmp_path):
    import os
    import subprocess
    import sys

    from arcade_bench.recovery.run_arcade import run_arcade

    rd = tmp_path / "killed"
    p = subprocess.run([sys.executable, "-m", "arcade_bench.recovery.run_arcade", "--scripted", "T1",
                        "--checkpoint-policy", "priority", "--checkpoint-budget", "0.02", "--kill", "B:6",
                        "--run-dir", str(rd)], capture_output=True, text=True, env=os.environ, timeout=300)
    assert p.returncode == 137, p.stderr[-2000:]
    r = run_arcade(resume=True, run_dir=rd)
    assert r["pass"] and r["recovery"]["checkpoint_policy"] == "priority"


@pytest.mark.testbed
def test_crash_argument_and_per_agent_pace(tmp_path):
    from arcade_bench.recovery.run_arcade import run_arcade

    # T5 without its own crash of A; ``crash`` crashes B instead, and only B is slowed down.
    r = run_arcade(scripted="T5", inject=False, crash="B:3", run_dir=tmp_path / "r", checkpoint_policy="priority",
                   checkpoint_budget=0.02, scripted_tokens=TOKENS, scripted_pace_s={"B": 0.2})
    assert r["pass"]
    crash = [p for p in r["recovery"]["plans"] if p["fault"]["kind"] == "crash"]
    assert len(crash) == 1 and set(crash[0]["targets"]) == {"B"}
    b = r["agents"]["B"]["recovery"]
    assert b["crashes"] == 1 and b["discarded_tokens"] >= 0 and b["discarded_steps"] >= 0
    assert b["unsaved"]["active_s"] >= 0.2 * 4  # B's four working steps each paused 0.2 s
    assert all(rec["recovery"]["crashes"] == 0 for a, rec in r["agents"].items() if a != "B")


# ---- workload W and the harness report -------------------------------------------------------------
def test_workload_w_pads_each_working_step_but_not_waits(tmp_path):
    from arcade_bench.recovery.scripted import SCENARIOS, WORKLOADS, crash_models, workload_models
    from arcade_bench.tasks import TaskSet

    ts = TaskSet.load()
    pads = {"A": 2, "B": 1, "C": 1, "D": 3}
    base, w = crash_models(ts, tmp_path), workload_models(ts, tmp_path, pads=pads)
    for a, pad in pads.items():
        steps, padded = base[a].script, w[a].script
        work = [s for s in steps if not s[0].startswith("Wait")]
        assert len(padded) == len(steps) + pad * len(work)
        assert [s for s in padded if s[0] != "Keep working."] == steps  # the real steps, in order
        for i, s in enumerate(padded[:-1]):
            if s[0].startswith("Wait"):
                assert padded[i + 1][0] != "Keep working."
    assert "W" in WORKLOADS and "W" not in SCENARIOS  # compare_recovery runs SCENARIOS only


def test_cli_passes_crash_and_checkpoint_flags(monkeypatch):
    import sys

    from arcade_bench.recovery import run_arcade as ra

    seen = {}

    def fake(**kw):
        seen.update(kw)
        return {"agents": {}, "scenario": "W", "strategy": "arcade", "pass": True, "tasks_passed": 4,
                "recovery": {"faults": 0}, "resumed": None, "parallel_agent_wall_time_s": 0.0, "cost_usd": 0.0,
                "run_dir": "x"}

    monkeypatch.setattr(ra, "run_arcade", fake)
    monkeypatch.setattr(sys, "argv", ["run_arcade", "--scripted", "W", "--crash", "D:8", "--checkpoint-policy",
                                      "priority", "--checkpoint-budget", "0.03"])
    ra.main()
    assert seen["scripted"] == "W" and seen["crash"] == "D:8"
    assert seen["checkpoint_policy"] == "priority" and seen["checkpoint_budget"] == 0.03


def test_harness_report_tables():
    from arcade_bench.recovery.ckpt_harness import POLICIES, to_markdown

    def row(policy, loss, crash=None, lost=None):
        return {"policy": policy, "crash": crash, "pass": True, "expected_loss_tokens": loss,
                "per_agent_loss": {"A": loss, "B": loss}, "worst_tokens": 2 * loss, "overhead": 0.05,
                "crash_lost_tokens": lost, "crash_lost_steps": 1 if lost else None}
    report = {"budget": 0.05, "tokens_per_step": {"A": 1, "B": 2}, "pace_s": {"A": 0.1, "B": 0.2}, "repeats": 1,
              "no_crash": [row("every_step", 1.0)] + [row(p, 10.0) for p in POLICIES],
              "crash": [row(p, 0, c, n) for c in ("B:10", "B:2") for n, p in enumerate(POLICIES, 1)]}
    md = to_markdown(report)
    assert "| **priority** | 10 |" in md
    assert md.index("| B:2 |") < md.index("| B:10 |")  # crashes sorted by step
    assert "| **total** | **2** | **4** | **6** |" in md
