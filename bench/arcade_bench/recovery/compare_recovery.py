"""Recovery comparison on TinyDB: ARCADE vs other recovery strategies vs the isolated / shared baselines.

For every scenario in ``scripted.SCENARIOS`` this runs:

* a fault-free reference: the same scripts without the injected fault or crash;
* the scenario under each of its recovery strategies (ARCADE and the comparison strategies);
* for scenarios with a ``baseline_fault``, the isolated and shared baselines (``run_parallel``) with the same
  mutation injected into A's ``flatten``, plus their fault-free runs.

All of it is scripted, so it costs nothing and needs no API key. It takes a few minutes. Run from ``bench/``:

    ../.venv/bin/python -m arcade_bench.recovery.compare_recovery            # all scenarios
    ../.venv/bin/python -m arcade_bench.recovery.compare_recovery T1 T2      # a subset

It writes ``bench/results/recovery_comparison.md`` and ``.json``.

Metrics, per run:
  pass / tasks   final integrated workspace: all four hidden tests plus the original regression suite
  stale tests    agent-written tests (golden snapshots) left failing in the final workspace. Grading ignores
                 them (``tasks.grade``), but a snapshot computed from faulty upstream code is corrupted work
                 that a strategy failed to redo
  steps          model steps by all agents (+extra over the fault-free reference)
  discarded      steps thrown away by rollbacks
  clean extra    extra steps by agents the fault never reached (``Scenario.clean``): work a strategy
                 redid without need
  rolled back    agents restored to a checkpoint
  missed         agents whose own work was corrupted (``Scenario.needs``) but which were not rolled back
  over           agents rolled back although neither corrupted nor the faulty producer
  left out       latest versions the final integration could not merge (``GitExchange.integrate`` skips a
                 producer's version that conflicts), so that agent's work is missing from the final product
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from .. import BENCH
from ..run_parallel import run_parallel
from .faults import FaultInjector
from .run_arcade import run_arcade
from .scripted import SCENARIOS, Scenario

RESULTS = BENCH / "results"


def _steps(r: dict) -> dict[str, int]:
    return {a: rec["n_steps"] for a, rec in r["agents"].items()}


def stale_tests(r: dict) -> int:
    """Agent-written tests failing in the final workspace (each task's grading reruns the same ``tests/``)."""
    return max((t["agent_tests"]["failed"] + t["agent_tests"]["errors"]
                for t in r["final_tests"].values() if "agent_tests" in t), default=0)


def summarize(r: dict, ref: dict, sc: Scenario) -> dict:
    steps, base = _steps(r), _steps(ref)
    extra = {a: steps[a] - base[a] for a in steps}
    rolled = sorted(a for a, rec in r["agents"].items() if rec["recovery"]["rollbacks"] > 0)
    producer = {(sc.fault or sc.crash or sc.outage or {}).get("agent")}
    return {
        "scenario": sc.name, "strategy": r["strategy"], "pass": r["pass"], "tasks_passed": r["tasks_passed"],
        "stale_tests": stale_tests(r), "steps": sum(steps.values()), "extra_steps": sum(extra.values()), "steps_by_agent": steps,
        "extra_by_agent": extra,
        "discarded_steps": sum(rec["recovery"]["discarded_steps"] for rec in r["agents"].values()),
        "clean_extra_steps": sum(max(0, extra[a]) for a in sc.clean),
        "rolled_back": rolled,
        "missed": sorted(set(sc.needs) - set(rolled)),
        "over": sorted(set(rolled) - set(sc.needs) - producer),
        "left_out": sorted(r["integration"].get("skipped", [])),
        "wall_s": r["parallel_agent_wall_time_s"], "faults": r["recovery"]["faults"],
        "verifications": len(r["recovery"]["verifications"]),
        "injected": r["recovery"]["injected"], "run_dir": r["run_dir"],
    }


def baseline_runs(sc: Scenario, runs: Path) -> list[dict]:
    out = []
    for mode in ("isolated", "shared"):
        row = {"scenario": sc.name, "mode": mode}
        for label, fault in (("fault_free", None), ("with_fault", sc.baseline_fault)):
            hooks = None
            injector = None
            if fault is not None:
                injector = FaultInjector(**fault)
                hooks = {fault["agent"]: [injector.step_hook]}
            r = run_parallel(mode, scripted=True, run_dir=runs / f"{sc.name}-{mode}-{label}", agent_hooks=hooks)
            row[label] = {"pass": r["pass"], "tasks_passed": r["tasks_passed"],
                          "steps": sum(a["n_steps"] for a in r["agents"].values()),
                          "injected": injector.record if injector and injector.fired else None}
        out.append(row)
    return out


def run_all(names: list[str], runs: Path) -> dict:
    report: dict = {"scenarios": {}, "strategy_runs": [], "baseline_runs": []}
    for name in names:
        sc = SCENARIOS[name]
        report["scenarios"][name] = {"description": sc.description, "needs": sorted(sc.needs),
                                     "clean": sorted(sc.clean), "verify": sorted(sc.verify)}
        ref = run_arcade(scripted=name, inject=False, run_dir=runs / f"{name}-reference")
        report["scenarios"][name]["reference"] = {"pass": ref["pass"], "steps": sum(_steps(ref).values()),
                                                  "steps_by_agent": _steps(ref)}
        for strategy in sc.strategies:
            r = run_arcade(scripted=name, strategy=strategy, run_dir=runs / f"{name}-{strategy}")
            row = summarize(r, ref, sc)
            report["strategy_runs"].append(row)
            print(f"  {name} {strategy:13s} pass={row['pass']} tasks={row['tasks_passed']}/4 "
                  f"stale_tests={row['stale_tests']} steps={row['steps']} "
                  f"(+{row['extra_steps']}) discarded={row['discarded_steps']} clean_extra={row['clean_extra_steps']} "
                  f"rolled={row['rolled_back']} missed={row['missed']} over={row['over']}", flush=True)
        if sc.baseline_fault:
            for row in baseline_runs(sc, runs):
                report["baseline_runs"].append(row)
                print(f"  {name} {row['mode']:13s} fault-free {row['fault_free']['tasks_passed']}/4, "
                      f"with fault {row['with_fault']['tasks_passed']}/4", flush=True)
    return report


def _yes(v: bool) -> str:
    return "yes" if v else "**no**"


def _left_out(row: dict) -> str:
    left = row.get("left_out", [])
    return f"**{', '.join(left)}**" if left else "-"


def to_markdown(report: dict) -> str:
    lines = ["# Recovery comparison on TinyDB (scripted, zero cost)", "",
             "Generated by `python -m arcade_bench.recovery.compare_recovery`. One run per cell: the scripts are",
             "deterministic, but thread timing can shift step counts by one or two for strategies that roll back",
             "agents mid-task. Final pass uses the harness grading (hidden tests plus the original suite); stale",
             "tests are agent-written golden snapshots left failing, which grading ignores. \"Left out of final\"",
             "lists latest versions the final integration could not merge, so that agent's work is missing.", ""]
    for name, info in report["scenarios"].items():
        lines += [f"## {name}: {info['description']}", "",
                  f"Ground truth: corrupted work in {', '.join(info['needs']) or 'nobody'}; clean: "
                  f"{', '.join(info['clean']) or '-'}; verified publishes: {', '.join(info['verify']) or 'none'}. "
                  f"Fault-free reference: {info['reference']['steps']} steps, pass={info['reference']['pass']}.", "",
                  "| Strategy | Final pass | Stale tests | Steps (+extra) | Discarded | Clean agents' extra | Rolled back "
                  "| Missed | Over | Left out of final |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for row in (r for r in report["strategy_runs"] if r["scenario"] == name):
            stale = f"**{row['stale_tests']}**" if row["stale_tests"] else "0"
            lines.append(f"| {row['strategy']} | {_yes(row['pass'])} ({row['tasks_passed']}/4) | {stale} | {row['steps']} "
                         f"(+{row['extra_steps']}) | {row['discarded_steps']} | {row['clean_extra_steps']} | "
                         f"{', '.join(row['rolled_back']) or '-'} | {', '.join(row['missed']) or '-'} | "
                         f"{', '.join(row['over']) or '-'} | {_left_out(row)} |")
        base = [r for r in report["baseline_runs"] if r["scenario"] == name]
        if base:
            lines += ["", "Same fault injected into A's `flatten` in the baselines (`run_parallel --scripted`):", "",
                      "| Baseline | Fault-free | With the fault |", "|---|---|---|"]
            for r in base:
                lines.append(f"| {r['mode']} | {r['fault_free']['tasks_passed']}/4 | {r['with_fault']['tasks_passed']}/4 |")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("scenarios", nargs="*", default=sorted(SCENARIOS))
    parser.add_argument("--out", type=Path, default=RESULTS)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="arcade-compare-") as tmp:
        report = run_all(args.scenarios, Path(tmp))
    args.out.mkdir(parents=True, exist_ok=True)
    for row in report["strategy_runs"]:
        row.pop("run_dir", None)
    (args.out / "recovery_comparison.json").write_text(json.dumps(report, indent=2, default=str))
    (args.out / "recovery_comparison.md").write_text(to_markdown(report))
    print(f"-> {args.out / 'recovery_comparison.md'}", file=sys.stderr)


if __name__ == "__main__":
    main()
