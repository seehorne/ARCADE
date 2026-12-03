"""Checkpoint scheduling policies compared in simulation, with the real scheduler (``ckpt_schedule.py``).

A discrete-event simulation of agents taking steps. It runs the same ``CheckpointScheduler`` the controller uses,
on a simulated clock. Each agent has a profile: seconds and tokens per step, the cost of a snapshot of its
workspace, and how often it shares code (a publish or a pull, which requires a checkpoint). Step times and tokens
vary randomly around the profile. Every policy sees the same random sequence for each agent (common random
numbers), so differences come from the policy alone.

**Metric: expected loss per crash.** If an agent crashes at a moment chosen uniformly at random, it loses the work
it has not saved: its unsaved tokens at that moment. Integrating each agent's unsaved tokens over time and averaging
over agents gives the expected tokens lost per crash. The step in flight is lost under every policy alike and is
left out, so checkpointing every step scores 0. Overhead is snapshot seconds per wall-clock second (the budget's
unit). Worst case is the most unsaved tokens any agent ever had, which shows starvation.

Run from ``bench/``::

    ../.venv/bin/python -m arcade_bench.recovery.ckpt_sim      # writes results/checkpoint_priority.{md,json}
"""

from __future__ import annotations

import heapq
import json
import math
import random
from dataclasses import asdict, dataclass
from pathlib import Path

from .ckpt_schedule import BUDGETED, CheckpointScheduler, Weights

RESULTS = Path(__file__).resolve().parents[2] / "results"


@dataclass(frozen=True)
class Profile:
    name: str
    step_s: float  # mean seconds per step
    step_tokens: float  # mean tokens per step
    snapshot_s: float  # mean cost of a checkpoint of this agent's workspace
    share_every: int = 0  # a publish or pull (required checkpoint) every this many steps; 0: never


FLEETS: dict[str, tuple[str, list[Profile]]] = {
    "diamond": ("TinyDB-like diamond. D is the hard task: long steps with a long context, so many tokens per step", [
        Profile("A", 3.0, 1500, 0.08, 6), Profile("B", 5.0, 4000, 0.10, 8),
        Profile("C", 5.0, 4000, 0.10, 8), Profile("D", 10.0, 30000, 0.15, 12)]),
    "big_workspace": ("As diamond, but B works cheaply in a large workspace (0.8 s snapshots) and shares rarely", [
        Profile("A", 3.0, 1500, 0.08, 6), Profile("B", 4.0, 1500, 0.80, 20),
        Profile("C", 5.0, 4000, 0.10, 8), Profile("D", 10.0, 30000, 0.15, 12)]),
    "uniform": ("Four identical agents (sanity check: no policy should win)", [
        Profile(x, 5.0, 4000, 0.10, 8) for x in "ABCD"]),
}
POLICIES = ("every_step", "interval:4", "fifo", "most_unsaved", "priority")
BUDGETS = (0.03, 0.05, 0.08)  # share of wall-clock time spent snapshotting, required checkpoints included


def simulate(profiles: list[Profile], policy: str, *, budget: float = 0.05, horizon_s: float = 3600.0,
             seed: int = 0, weights: Weights = Weights(), burst_s: float = 1.0) -> dict:
    clock = [0.0]
    sched = (CheckpointScheduler(policy, budget=budget, burst_s=burst_s, weights=weights, clock=lambda: clock[0])
             if policy in BUDGETED else None)
    every = int(policy.split(":")[1]) if policy.startswith("interval:") else 1
    rngs = [random.Random(f"{seed}-{i}") for i in range(len(profiles))]  # steps: same sequence under every policy
    snap_rngs = [random.Random(f"{seed}-{i}-snapshot") for i in range(len(profiles))]
    n = len(profiles)
    unsaved_tok, unsaved_s, unsaved_n = [0.0] * n, [0.0] * n, [0] * n
    exposure, last, worst = [0.0] * n, [0.0] * n, [0.0] * n
    steps, since_ckpt = [0] * n, [0] * n
    snap_s, scheduled, required = [0.0] * n, [0] * n, [0] * n

    def settle(i: int, t: float) -> None:
        exposure[i] += unsaved_tok[i] * (t - last[i])
        last[i] = t

    def snapshot(i: int, t: float, is_required: bool) -> float:
        p = profiles[i]
        dur = p.snapshot_s * snap_rngs[i].uniform(0.8, 1.2)
        settle(i, t)
        unsaved_tok[i] = unsaved_s[i] = 0.0
        unsaved_n[i] = since_ckpt[i] = 0
        snap_s[i] += dur
        if sched is not None:
            sched.charge(p.name, dur, required=is_required)
        (required if is_required else scheduled)[i] += 1
        return dur

    events = [(0.0, i) for i in range(n)]
    heapq.heapify(events)
    while events:
        t, i = heapq.heappop(events)
        if t >= horizon_s:
            continue
        clock[0] = t
        p = profiles[i]
        rng = rngs[i]
        step_dur = p.step_s * rng.uniform(0.5, 1.5)
        step_tok = p.step_tokens * rng.uniform(0.5, 1.5)
        share = p.share_every and steps[i] % p.share_every == 0
        pause = 0.0
        if steps[i] == 0 or share:
            pause = snapshot(i, t, True)
        elif sched is None:
            since_ckpt[i] += 1
            if since_ckpt[i] >= every:
                pause = snapshot(i, t, False)
        elif sched.offer(p.name, unsaved_tok[i], unsaved_s[i], unsaved_n[i]):
            pause = snapshot(i, t, False)
        end = t + pause + step_dur
        settle(i, min(end, horizon_s))
        if end < horizon_s:
            unsaved_tok[i] += step_tok
            unsaved_s[i] += step_dur
            unsaved_n[i] += 1
            worst[i] = max(worst[i], unsaved_tok[i])
        steps[i] += 1
        heapq.heappush(events, (end, i))
    for i in range(n):
        settle(i, horizon_s)
    per_agent = {p.name: {"expected_loss_tokens": round(exposure[i] / horizon_s, 1), "worst_tokens": round(worst[i]),
                          "steps": steps[i], "scheduled": scheduled[i], "required": required[i],
                          "overhead": round(snap_s[i] / horizon_s, 4)}
                 for i, p in enumerate(profiles)}
    return {"policy": policy, "budget": budget if sched is not None else None,
            "expected_loss_tokens": round(sum(exposure) / horizon_s / n, 1),
            "worst_tokens": round(max(worst)),
            "overhead": round(sum(snap_s) / horizon_s, 4),  # same unit as the budget
            "agents": per_agent}


def random_fleet(rng: random.Random) -> list[Profile]:
    def logu(lo: float, hi: float) -> float:
        return math.exp(rng.uniform(math.log(lo), math.log(hi)))
    return [Profile(x, logu(2, 20), logu(300, 8000), logu(0.05, 1.0), rng.randint(4, 16)) for x in "ABCD"]


def sweep(n_fleets: int = 200, budget: float = 0.02, seed: int = 0, horizon_s: float = 3600.0) -> dict:
    """Random four-agent fleets: how often, and by how much, ``priority`` beats each other budgeted policy."""
    rng = random.Random(f"sweep-{seed}")
    ratios: dict[str, list[float]] = {p: [] for p in BUDGETED if p != "priority"}
    worst_ratio: dict[str, list[float]] = {p: [] for p in ratios}
    for k in range(n_fleets):
        fleet = random_fleet(rng)
        ours = simulate(fleet, "priority", budget=budget, seed=k, horizon_s=horizon_s)
        for p in ratios:
            other = simulate(fleet, p, budget=budget, seed=k, horizon_s=horizon_s)
            ratios[p].append(ours["expected_loss_tokens"] / max(other["expected_loss_tokens"], 1e-9))
            worst_ratio[p].append(ours["worst_tokens"] / max(other["worst_tokens"], 1e-9))

    def summary(xs: list[float]) -> dict:
        s = sorted(xs)
        return {"priority_better": sum(x < 0.99 for x in xs), "tie": sum(0.99 <= x <= 1.01 for x in xs),
                "priority_worse": sum(x > 1.01 for x in xs), "median_ratio": round(s[len(s) // 2], 3),
                "p10_ratio": round(s[len(s) // 10], 3), "p90_ratio": round(s[(9 * len(s)) // 10], 3)}

    return {"fleets": n_fleets, "budget": budget,
            "vs": {p: {"expected_loss": summary(ratios[p]), "worst_case": summary(worst_ratio[p])} for p in ratios}}


def run_all(seeds: int = 5) -> dict:
    report: dict = {"fleets": {}, "sweep": {}}
    for name, (desc, fleet) in FLEETS.items():
        rows = []
        for budget in BUDGETS:
            for policy in POLICIES:
                if policy not in BUDGETED and budget != BUDGETS[0]:
                    continue  # unbudgeted references do not depend on the budget
                runs = [simulate(fleet, policy, budget=budget, seed=s) for s in range(seeds)]
                rows.append({"policy": policy, "budget": runs[0]["budget"],
                             "expected_loss_tokens": round(sum(r["expected_loss_tokens"] for r in runs) / seeds, 1),
                             "worst_tokens": round(sum(r["worst_tokens"] for r in runs) / seeds),
                             "overhead": round(sum(r["overhead"] for r in runs) / seeds, 4),
                             "per_agent_loss": {a: round(sum(r["agents"][a]["expected_loss_tokens"] for r in runs) / seeds)
                                                for a in runs[0]["agents"]}})
        report["fleets"][name] = {"description": desc, "profiles": [asdict(p) for p in fleet], "rows": rows}
    for budget in BUDGETS:
        report["sweep"][str(budget)] = sweep(budget=budget)
    return report


def to_markdown(report: dict) -> str:
    lines = ["# Checkpoint scheduling: prioritizing expensive progress (simulation)", "",
             "Generated by `python -m arcade_bench.recovery.ckpt_sim`. A discrete-event simulation that runs the",
             "real `CheckpointScheduler` on a simulated clock (one hour per run, mean of 5 seeds). **Expected loss**:",
             "the tokens an agent loses if it crashes at a random moment, averaged over agents (the step in flight,",
             "lost alike under every policy, is left out). **Worst**: the most unsaved tokens any agent ever had.",
             "**Overhead**: snapshot seconds per wall-clock second, required checkpoints included. Budgeted policies",
             "get the same budget; only the ranking differs. `every_step` and `interval:4` have no budget.", ""]
    for name, info in report["fleets"].items():
        lines += [f"## {name}: {info['description']}", "",
                  "| Agent | s/step | tokens/step | snapshot s | shares every |", "|---|---|---|---|---|"]
        lines += [f"| {p['name']} | {p['step_s']} | {p['step_tokens']} | {p['snapshot_s']} | {p['share_every']} steps |"
                  for p in info["profiles"]]
        agents = [p["name"] for p in info["profiles"]]
        lines += ["", "| Policy | Budget | Expected loss (tokens) | Worst | Overhead | "
                  + " | ".join(f"Loss {a}" for a in agents) + " |",
                  "|---|---|---|---|---|" + "---|" * len(agents)]
        for r in info["rows"]:
            name_ = f"**{r['policy']}**" if r["policy"] == "priority" else r["policy"]
            budget = f"{r['budget']:.0%}" if r["budget"] is not None else "none"
            lines.append(f"| {name_} | {budget} | {r['expected_loss_tokens']:.0f} | {r['worst_tokens']} | "
                         f"{r['overhead']:.1%} | " + " | ".join(str(r["per_agent_loss"][a]) for a in agents) + " |")
        lines.append("")
    lines += ["## Random fleets", "",
              "Four agents each, with seconds per step in [2, 20], tokens per step in [300, 8000], snapshot cost in",
              "[0.05, 1.0] s (all log-uniform), and a share every 4 to 16 steps. The ratio is priority's value over",
              "the other policy's, so below 1 means priority loses less. Better/worse count fleets beyond 1%.", "",
              "| Budget | Versus | Expected loss: better / tie / worse | Median ratio (p10, p90) | Worst case: better / tie / worse | Median ratio |",
              "|---|---|---|---|---|---|"]
    for budget, sw in report["sweep"].items():
        for other, v in sw["vs"].items():
            e, w = v["expected_loss"], v["worst_case"]
            lines.append(f"| {float(budget):.0%} | {other} | {e['priority_better']} / {e['tie']} / {e['priority_worse']} | "
                         f"{e['median_ratio']} ({e['p10_ratio']}, {e['p90_ratio']}) | "
                         f"{w['priority_better']} / {w['tie']} / {w['priority_worse']} | {w['median_ratio']} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    report = run_all()
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "checkpoint_priority.json").write_text(json.dumps(report, indent=1))
    (RESULTS / "checkpoint_priority.md").write_text(to_markdown(report))
    print(to_markdown(report))
    print(f"-> {RESULTS / 'checkpoint_priority.md'}")


if __name__ == "__main__":
    main()
