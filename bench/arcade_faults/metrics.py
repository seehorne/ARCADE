"""Turn a fault run into `fault_result.json`, the same way for every system.

Inputs:
- the injector's artifacts (`timeline.jsonl`, `injections.jsonl`, `injector.json`, `spec.json`);
- a normalized system record from `normalize_arcade` or `normalize_openhands` (final grades,
  totals, and a per-LLM-call activity series);
- optionally the matching control's `fault_result.json`, for excess cost and completion delays.

Every metric is observed from outside the system, at probe granularity (default 15 s).
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

CONFLICT_RE = re.compile(r"CONFLICT|merge --abort|Automatic merge failed|version conflict|"
                         r"patch failed|does not apply", re.IGNORECASE)


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


# ------------------------------------------------------------------ system records

def normalize_arcade(result: dict) -> dict:
    """ARCADE `run_parallel` result.json -> normalized record. Token activity is exact."""
    calls = []
    for tid, agent in result["agents"].items():
        for step in agent.get("steps", []):
            calls.append({"t": step["t_start"], "agent": tid,
                          "tokens": step.get("input_tokens", 0) + step.get("output_tokens", 0)})
    conflicts = sum(a["metrics"].get("reported_conflict_command_count", 0) for a in result["agents"].values())
    return {
        "system": "arcade", "model": next(iter(result["agents"].values()))["model"],
        "final": {tid: t["pass"] for tid, t in result["final_tests"].items()},
        "agent_tests_failing": max((t.get("agent_tests", {}).get("failed", 0) + t.get("agent_tests", {}).get("errors", 0)
                                    for t in result["final_tests"].values()), default=None),
        "tokens_total": result["tokens"]["total_tokens"], "cost_usd": result["cost_usd"],
        "wall_s": result["parallel_agent_wall_time_s"], "calls": calls,
        "activity_estimated": False, "conflicts": conflicts,
        "conflict_source": "ARCADE command-output heuristic (README)",
    }


def _event_time(raw: str) -> float:
    """OpenHands event timestamps are naive UTC ISO strings."""
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _agent_key(name: str) -> str:
    return name.replace("-", "_")


def normalize_openhands(output_dir: Path, system: str) -> dict:
    """STORM/CAID output directory -> normalized record.

    Their events carry timestamps but no per-call tokens, so each LLM call is assigned the
    agent's average tokens per call (`activity_estimated: true`).
    """
    output_dir = Path(output_dir)
    report = json.loads((output_dir / "report.json").read_text())
    cost = json.loads((output_dir / "cost.json").read_text())
    agents = {"manager": cost["manager"], **cost.get("subagents", {})}
    totals = {_agent_key(k): v for k, v in agents.items()}

    calls_by_agent: dict[str, list[float]] = {}
    for path in sorted((output_dir / "agent_events").glob("*_events.jsonl")):
        agent = _agent_key(path.name[: -len("_events.jsonl")])
        seen = {}
        for ev in _jsonl(path):
            rid = ev.get("llm_response_id")
            if rid and rid not in seen and ev.get("timestamp"):
                seen[rid] = _event_time(ev["timestamp"])
        calls_by_agent[agent] = sorted(seen.values())
    calls = []
    for agent, times in calls_by_agent.items():
        total = (totals.get(agent) or {}).get("total_tokens", 0)
        per_call = total / len(times) if times else 0
        calls += [{"t": t, "agent": agent, "tokens": per_call} for t in times]

    conflicts = 0
    for log in output_dir.glob("run_*.log"):
        conflicts += sum(bool(CONFLICT_RE.search(l)) for l in log.read_text(errors="replace").splitlines())
    runtime = output_dir / "runtime.txt"
    return {
        "system": system, "model": cost.get("model"),
        "final": {tid: t["pass"] for tid, t in report["tasks"].items()},
        "agent_tests_failing": max((t["agent_tests"].get("failed", 0) + t["agent_tests"].get("errors", 0)
                                    for t in report["tasks"].values() if "agent_tests" in t), default=None),
        "tokens_total": sum(v.get("total_tokens", 0) for v in agents.values()),
        "cost_usd": round(sum(v.get("cost", 0.0) for v in agents.values()), 6),
        "wall_s": float(runtime.read_text().split()[0]) if runtime.is_file() else None,
        "calls": calls, "activity_estimated": True, "conflicts": conflicts,
        "conflict_source": "log lines matching merge/version-conflict patterns (heuristic)",
    }


# ------------------------------------------------------------------ fault metrics

def _first_pass(timeline: list[dict], tasks: list[str], after: float = 0.0) -> float | None:
    for obs in timeline:
        if obs["t"] >= after and tasks and all(obs["tests"].get(t) for t in tasks):
            return obs["t"]
    return None


def _rel(t: float | None, t0: float) -> float | None:
    return None if t is None else round(t - t0, 3)


def _settled_all_pass(timeline: list[dict], tasks: list[str]) -> float | None:
    """Start of the final stretch in which every task passes at every probe; None if the run ends
    with any task failing. Not the first all-pass: a fault can break tasks after that, and the
    repair belongs to the run's real work, not to the tail after it."""
    start = None
    for obs in timeline:
        if tasks and all(obs["tests"].get(t) for t in tasks):
            start = obs["t"] if start is None else start
        else:
            start = None
    return start


def _phase(calls: list[dict], tokens_total: float, cost_usd: float, wall_s: float | None) -> dict:
    tokens = sum(c["tokens"] for c in calls)
    by_agent: dict[str, int] = {}
    for c in calls:
        by_agent[c["agent"]] = by_agent.get(c["agent"], 0) + 1
    return {"wall_s": None if wall_s is None else round(wall_s, 3), "llm_calls": len(calls),
            "llm_calls_by_agent": dict(sorted(by_agent.items())), "tokens": round(tokens),
            # Per-call cost is not recorded: the run's cost is spread over calls by tokens.
            "cost_usd": round(cost_usd * tokens / tokens_total, 6) if tokens_total else 0.0}


def phases(timeline: list[dict], tasks: list[str], record: dict, t0: float) -> dict:
    """Split the run at the moment all tasks pass for good (see `_settled_all_pass`).

    `until_all_pass` is the work it took to get there; `after_all_pass` is what the system spends
    because it does not stop once everything passes (follow-up rounds, final review). The run's end
    is the injector's last probe, which is taken when the agents stop (before grading).
    """
    settled = _settled_all_pass(timeline, tasks)
    cutoff, how = settled, "all tasks pass at every later probe of the integration point"
    # Commit-mode systems (CAID) merge late, so the integration point can only see the end of the run;
    # their saved repo tells when each task's code first passed (see commits.py). Never later than
    # the integration point, and nothing if the run does not end with everything passing.
    commit_info = record.get("commit_cutoff")
    if settled is not None and commit_info and commit_info.get("cutoff_t") is not None:
        cutoff = min(settled, commit_info["cutoff_t"])
        how = "every task passes in some commit of the saved repo (commits.py), capped at the integration point"
    end = timeline[-1]["t"] if timeline else t0
    calls = record["calls"]
    total = sum(c["tokens"] for c in calls)
    out = {"cutoff": how, "cutoff_s": _rel(cutoff, t0), "integration_all_pass_s": _rel(settled, t0),
           "run_end_s": _rel(end, t0), "tokens_estimated": record["activity_estimated"],
           "cost_estimated": True}
    if commit_info:
        out["commit_cutoff"] = commit_info | {
            "task_pass_s": {k: _rel(v, t0) for k, v in (commit_info.get("task_pass_t") or {}).items()}}
    if cutoff is None:
        return out | {"until_all_pass": None, "after_all_pass": None}
    return out | {
        "until_all_pass": _phase([c for c in calls if c["t"] <= cutoff], total, record["cost_usd"], cutoff - t0),
        "after_all_pass": _phase([c for c in calls if c["t"] > cutoff], total, record["cost_usd"], end - cutoff),
    }


def compute(fault_dir: Path, record: dict, control: dict | None = None) -> dict:
    fault_dir = Path(fault_dir)
    spec = json.loads((fault_dir / "spec.json").read_text())
    summary = json.loads((fault_dir / "injector.json").read_text())
    timeline = sorted(_jsonl(fault_dir / "timeline.jsonl"), key=lambda o: o["t"])
    t0 = summary["t0"]
    tasks = sorted(record["final"])
    end = timeline[-1]["t"] if timeline else t0

    applied = [s for s in summary["steps"] if s["status"] in ("applied", "already_applied")]
    first_inject = min((s["applied_at"] for s in applied), default=None)
    last_inject = max((s["applied_at"] for s in applied), default=None)

    first_pass = {tid: _rel(_first_pass(timeline, [tid]), t0) for tid in tasks}
    order = [tid for tid, _ in sorted(((t, v) for t, v in first_pass.items() if v is not None),
                                      key=lambda kv: kv[1])]
    probe_errors = sum(1 for o in timeline if o.get("probe_error"))
    out = {
        # A run whose probes mostly failed observed nothing; never report it as "not triggered".
        "valid": bool(timeline) and probe_errors <= len(timeline) // 2,
        "fault": spec["id"], "failure_mode": spec["failure_mode"],
        "system": record["system"], "model": record["model"],
        "outcome": {
            "final_pass": record["final"], "tasks_passed": sum(record["final"].values()),
            # Tests in tests/ as the agents left it (original + agent-written) that fail at the end.
            # Not part of grading; a nonzero count under a fault means the agents' own tests saw it.
            "agent_tests_failing": record.get("agent_tests_failing"),
            "pass": all(record["final"].values()),
            # Only meaningful if the fault actually landed.
            "faulted_tasks_recovered": (all(record["final"].get(t, False) for t in spec["faulted_tasks"])
                                        if spec["faulted_tasks"] and first_inject is not None else None),
        },
        "injection": {
            "triggered": summary["triggered_at"] is not None,
            "trigger_expired": summary["trigger_expired"],
            "triggered_at_s": _rel(summary["triggered_at"], t0),
            "first_injection_s": _rel(first_inject, t0),
            "steps": [{k: s.get(k) for k in ("label", "status", "attempts", "fired_by", "progress_at_apply",
                                              "detail")} | {
                "applied_at_s": _rel(s["applied_at"], t0)} for s in summary["steps"]],
            "steps_not_landed": sum(s["status"] != "applied" and s["status"] != "already_applied"
                                    for s in summary["steps"]),
            # Progress = changes the system made to the integrated code. If none happened after the
            # first injection, the system had stopped working: the fault was never exercised.
            "progress_events": summary.get("progress_events"),
            "progress_after_injection": (None if not applied else
                                         summary.get("progress_events", 0) - min(s.get("progress_at_apply") or 0
                                                                                  for s in applied)),
            "exercised": bool(applied) and summary.get("progress_events", 0) > min(
                (s.get("progress_at_apply") or 0 for s in applied), default=0),
            "injector_errors": summary["errors"],
            "probe_count": len(timeline),
            "probe_interval_s": spec.get("interval_s"),
            "probe_errors": sum(1 for o in timeline if o.get("probe_error")),
            "first_probe_error": next((o["probe_error"][-300:] for o in timeline if o.get("probe_error")), None),
        },
        "timeline": {"first_pass_s": first_pass, "completion_order": order},
        "totals": {"tokens": record["tokens_total"], "cost_usd": record["cost_usd"], "wall_s": record["wall_s"]},
        "phases": phases(timeline, tasks, record, t0),
        "conflicts": {"count": record["conflicts"], "source": record["conflict_source"]},
    }

    # --- propagation: how long the fault stayed, and how far it spread
    resolved_at = None
    if first_inject is not None and (spec.get("signature") or spec["faulted_tasks"]):
        for obs in timeline:
            if obs["t"] <= first_inject:
                continue
            sig = obs.get("signature")
            gone = (not sig["present"]) if (spec.get("signature") and sig) else \
                all(obs["tests"].get(t) for t in spec["faulted_tasks"])
            if gone:
                resolved_at = obs["t"]
                break
        # A scheduled restore (W1) is the injector's repair, not the system's.
        restores = [s["applied_at"] for s in applied if s["applied_at"] != first_inject]
        resolved_by = None if resolved_at is None else (
            "injector" if restores and min(restores) <= resolved_at else "system")
        window = [o for o in timeline if first_inject < o["t"] <= (resolved_at or end)]
        passed_before = {tid: (first_pass[tid] is not None and first_pass[tid] + t0 <= first_inject)
                         for tid in tasks}
        broken = [sum(1 for tid in tasks if passed_before[tid] and o["tests"].get(tid) is False)
                  for o in window]
        heads = {o["head"] for o in window} if spec["write_mode"] == "commit" else \
            {tuple(o["line_hashes"]) for o in window}
        out["propagation"] = {
            "resolved": resolved_at is not None, "resolved_by": resolved_by,
            "detection_latency_s": None if resolved_at is None else round(resolved_at - first_inject, 3),
            "max_tasks_broken": max(broken, default=0),
            "tasks_failing_while_faulty": sorted({tid for o in window for tid in tasks
                                                  if o["tests"].get(tid) is False}),
            "integrations_while_faulty": max(len(heads) - 1, 0),
        }

    # --- wasted work: effort in the fault window that does not survive
    if first_inject is not None:
        hard = spec["hard_tasks"]
        window_end = resolved_at or (_first_pass(timeline, hard, after=last_inject) if hard else None) or end
        before = [o for o in timeline if o["t"] <= first_inject]
        base_hashes = set(before[-1]["line_hashes"]) if before else set()
        final_hashes = set(timeline[-1]["line_hashes"]) if timeline else set()
        window_hashes = set()
        for o in timeline:
            if first_inject < o["t"] <= window_end:
                window_hashes |= set(o["line_hashes"])
        in_window = [c for c in record["calls"] if first_inject <= c["t"] <= window_end]
        out["wasted_work"] = {
            "window_s": round(window_end - first_inject, 3),
            "window_tokens": round(sum(c["tokens"] for c in in_window)),
            "window_llm_calls": len(in_window),
            "window_tokens_estimated": record["activity_estimated"],
            "lost_lines": len(window_hashes - base_hashes - final_hashes),
        }

    # --- priority inversion: did the hard task finish late on a moving base?
    if spec["hard_tasks"]:
        hard_done = _first_pass(timeline, spec["hard_tasks"])
        out["inversion"] = {
            "hard_tasks": spec["hard_tasks"],
            "hard_task_completion_s": _rel(hard_done, t0),
            "injections_while_hard_task_active": sum(
                1 for s in applied if hard_done is None or s["applied_at"] < hard_done),
        }

    # --- versus the matching control run
    if control is not None:
        ct = control["totals"]
        out["vs_control"] = {
            "excess_tokens": record["tokens_total"] - ct["tokens"],
            "excess_cost_usd": round(record["cost_usd"] - ct["cost_usd"], 6),
            "excess_wall_s": (None if record["wall_s"] is None or ct["wall_s"] is None
                              else round(record["wall_s"] - ct["wall_s"], 3)),
            "control_tasks_passed": control["outcome"]["tasks_passed"],
        }
        # The same, cut at each run's own all-tasks-pass point, so a different round budget (or any
        # other trailing activity) does not count as fault-caused work.
        mine_u = out["phases"].get("until_all_pass")
        ctl_u = (control.get("phases") or {}).get("until_all_pass")
        out["vs_control"]["until_all_pass"] = None if not (mine_u and ctl_u) else {
            "excess_tokens": mine_u["tokens"] - ctl_u["tokens"],
            "excess_cost_usd": round(mine_u["cost_usd"] - ctl_u["cost_usd"], 6),
            "excess_wall_s": round(mine_u["wall_s"] - ctl_u["wall_s"], 3),
            "excess_llm_calls": mine_u["llm_calls"] - ctl_u["llm_calls"],
        }
        if spec["hard_tasks"]:
            ctl_first = control["timeline"]["first_pass_s"]
            ctl_done = [ctl_first.get(t) for t in spec["hard_tasks"]]
            ctl = None if any(v is None for v in ctl_done) else max(ctl_done)
            mine = out["inversion"]["hard_task_completion_s"]
            out["inversion"]["control_completion_s"] = ctl
            out["inversion"]["completion_delay_s"] = None if (ctl is None or mine is None) else round(mine - ctl, 3)
    return out
