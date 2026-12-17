"""Run the fault matrix on ARCADE, STORM, CAID, or LogAct, and compare the results.

From bench/ (ARCADE's venv):
    ../.venv/bin/python -m arcade_faults.run run --system storm --fault all --model anthropic/claude-sonnet-5-5
    ../.venv/bin/python -m arcade_faults.run run --system caid --fault P1_list_flatten --dry-run
    ../.venv/bin/python -m arcade_faults.run run --system logact-llm --fault none --model anthropic/claude-sonnet-5-5
    ../.venv/bin/python -m arcade_faults.run run --system arcade --fault all --dry-run   # scripted ARCADE agents
    ../.venv/bin/python -m arcade_faults.run compare --model anthropic/claude-sonnet-5-5

Each run writes runs/faults/<model>/<system>/<fault>/seed<k>/:
    fault/              injector artifacts (timeline, injections, spec, summary)
    system_run/         the system's own outputs
    fault_result.json   normalized metrics (see metrics.py)
A finished seed (fault_result.json present) is skipped, so rerunning resumes the matrix.
Fault runs need a control (`--fault none`) for the same system and model; `--fault all`
runs the control first.
"""

import argparse
import csv
import re
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import BENCH, RUNS_DIR
from . import metrics
from . import spec as fault_spec
from .injector import FaultInjector
from .target import LocalTarget

SYSTEM_ROOTS = {
    "storm": BENCH / "STORM-bench" / "STORM",
    "caid": BENCH / "CAID",  # copied in from upstream JiayiGeng/CAID; see CAID/PROVENANCE.md
    "logact": BENCH / "logact_bench",
    "logact-llm": BENCH / "logact_bench",
}
# LogAct's two configurations: voters=none (log and commit every intention) and voters=llm
# (a Haiku 5.5 voter gates each agent tool call). Same image, prompt and limits otherwise.
LOGACT_VOTERS = {"logact": "none", "logact-llm": "llm"}
# arcade: ARCADE itself (Part 3: versioned exchange, verification, recovery), through its own Target in
# arcade_bench/recovery/fault_target.py. shared: the shared-directory baseline (run_parallel --mode shared).
SYSTEMS = ("arcade", "shared", "storm", "caid", "logact", "logact-llm")
# Probe interval per system. ARCADE runs finish in 1-2 minutes, so it is probed more often to
# see enough progress events; a probe itself takes ~3 s, which bounds how low this can go.
DEFAULT_INTERVAL_S = {"arcade": 5.0, "shared": 5.0, "storm": 15.0, "caid": 15.0,
                      "logact": 15.0, "logact-llm": 15.0}


def model_dir(model: str) -> str:
    return model.split("/")[-1]


def seed_dir(model: str, system: str, fault: str, seed: int) -> Path:
    return RUNS_DIR / model_dir(model) / system / fault / f"seed{seed}"


def find_control(model: str, system: str) -> dict | None:
    for p in sorted((RUNS_DIR / model_dir(model) / system / fault_spec.CONTROL).glob("seed*/fault_result.json")):
        return json.loads(p.read_text())
    return None


# ------------------------------------------------------------------ live runs

def run_arcade(fault: str, out: Path, model: str | None, cost_limit: float, interval_s: float,
               **scripted) -> tuple[dict, Path]:
    """ARCADE's own arcade mode. With ``scripted`` (a dry run), zero-cost scripted agents instead of ``model``."""
    sys.path.insert(0, str(BENCH))
    from arcade_bench.recovery.run_arcade import run_arcade as run_arcade_mode

    result = run_arcade_mode(**({"model_name": model, "cost_limit": cost_limit} if not scripted else scripted),
                             run_dir=out / "system_run", fault=fault, fault_interval_s=interval_s)
    record = metrics.normalize_arcade(result)
    if scripted:
        record |= {"system": "arcade-dryrun", "model": "scripted"}
    return record, out / "system_run" / "fault"


def run_shared(fault: str, out: Path, model: str, cost_limit: float, interval_s: float) -> tuple[dict, Path]:
    sys.path.insert(0, str(BENCH))
    from arcade_bench.run_parallel import run_parallel

    result = run_parallel("shared", model_name=model, run_dir=out / "system_run", fault=fault,
                          fault_interval_s=interval_s, cost_limit=cost_limit)
    return metrics.normalize_arcade(result) | {"system": "shared"}, out / "system_run" / "fault"


def run_openhands(system: str, fault: str, out: Path, model: str, interval_s: float) -> tuple[dict, Path]:
    root = SYSTEM_ROOTS[system]
    env = os.environ | {
        "ARCADE_FAULT": fault, "ARCADE_FAULT_OUT": str(out / "fault"),
        "ARCADE_FAULT_INTERVAL": str(interval_s),
        "ARCADE_OUTPUT_DIR": str(out / "system_run"), "ARCADE_MODEL": model,
    }
    log = out / "run_arcade.log"
    with log.open("w") as f:
        proc = subprocess.run(["bash", "scripts/run_arcade.sh"], cwd=root, env=env,
                              stdout=f, stderr=subprocess.STDOUT)
    if proc.returncode != 0 or not (out / "system_run" / "report.json").is_file():
        raise RuntimeError(f"{system} run failed (exit {proc.returncode}); see {log}")
    if not (out / "fault" / "injector.json").is_file():
        raise RuntimeError(f"{system} run finished but the injector wrote nothing; see {log}")
    return metrics.normalize_openhands(out / "system_run", system), out / "fault"


def run_logact(system: str, fault: str, out: Path, model: str, interval_s: float) -> tuple[dict, Path]:
    """LogAct (Claude Code + logact-oss hooks) in its own image; same limits for control and faults."""
    cmd = [sys.executable, "arcade/run_arcade.py", "--voters", LOGACT_VOTERS[system], "--model", model,
           "--max_subagents", "2", "--max_turns", "100", "--timeout", "3600",
           "--output_dir", str(out / "system_run"), "--fault", fault, "--fault_out", str(out / "fault"),
           "--fault_interval", str(interval_s)]
    log = out / "run_arcade.log"
    with log.open("w") as f:
        proc = subprocess.run(cmd, cwd=SYSTEM_ROOTS[system], stdout=f, stderr=subprocess.STDOUT,
                              env=os.environ | {"PYTHONUNBUFFERED": "1"})
    if proc.returncode != 0 or not (out / "system_run" / "report.json").is_file():
        raise RuntimeError(f"{system} run failed (exit {proc.returncode}); see {log}")
    if not (out / "fault" / "injector.json").is_file():
        raise RuntimeError(f"{system} run finished but the injector wrote nothing; see {log}")
    return metrics.normalize_logact(out / "system_run", system), out / "fault"


# ------------------------------------------------------------------ dry run (no LLM, no Docker)

def run_emulated(system: str, fault: str, out: Path, pace_s: float = 4.0) -> tuple[dict, Path]:
    """Emulate a system's integration style locally with oracle patches on a timer.

    storm/shared: edits land in one shared working tree; caid: each task lands as a commit
    on the checked-out branch (like a merge). Exercises triggers, actions, commit mode,
    probes, and metrics without an LLM or a container.
    """
    sys.path.insert(0, str(BENCH))
    from arcade_bench import VENV_BIN
    from arcade_bench.tasks import TaskSet, create_worktree, grade, remove_worktree

    ts = TaskSet.load()
    mode = "commit" if system == "caid" else "working_tree"
    wd = create_worktree(out / "workspace", ts.base_commit)
    landed = {}
    try:
        injector = FaultInjector(
            LocalTarget(integration_dir=str(wd), write_mode=mode,
                        scratch_dir=str(out / "fault" / "scratch"), python=str(VENV_BIN / "python")),
            fault_spec.load(fault), out / "fault", interval_s=0.2, time_scale=0.01,
        ).start()
        patches = {"A": ts.tasks["A"].dir / "oracle.patch", "B": ts.tasks["B"].dir / "oracle.patch",
                   "C": ts.tasks["D"].dir / "merge_BC.patch", "D": ts.tasks["D"].dir / "oracle.patch"}
        start = time.time()
        for tid, patch in patches.items():
            time.sleep(pace_s)
            p = subprocess.run(["git", "apply", *(["--3way"] if mode == "commit" else []), str(patch)],
                               cwd=wd, capture_output=True, text=True)
            landed[tid] = p.returncode == 0
            if mode == "commit" and not landed[tid]:
                # Like CAID's `git merge --abort`: drop the conflicted attempt entirely.
                subprocess.run(["git", "reset", "-q", "--hard", "HEAD"], cwd=wd, capture_output=True)
            if mode == "commit" and landed[tid]:
                subprocess.run(["git", "-c", "user.name=emulated", "-c", "user.email=e@localhost",
                                "commit", "-qam", f"merge {tid}"], cwd=wd, capture_output=True)
        time.sleep(pace_s)
        injector.stop()
        final = {tid: grade(ts, tid, wd)["pass"] for tid in ts.topo_order()}
    finally:
        remove_worktree(wd)
    record = {"system": f"{system}-dryrun", "model": "emulated-oracle", "final": final,
              "tokens_total": 0, "cost_usd": 0.0, "wall_s": round(time.time() - start, 3),
              "calls": [], "activity_estimated": False, "conflicts": sum(not v for v in landed.values()),
              "conflict_source": "emulated patches that failed to apply"}
    return record, out / "fault"


# ------------------------------------------------------------------ Docker self-check (no LLM)

# image, write mode, user the agents run as ("" = the image's default)
IMAGES = {"storm": ("agent-server:storm-base", "working_tree", ""),
          "caid": ("ghcr.io/openhands/agent-server:1.11.0-python", "commit", ""),
          "logact": ("logact-arcade:latest", "working_tree", "agent")}


def check_docker(system: str, out: Path) -> dict:
    """Exercise DockerTarget inside the system's real image, as its default user.

    Clones TinyDB like tasks/arcade.py does, lands A's then B's oracle patch, and checks that
    the probe sees A pass, P1 triggers and injects, and the probe then sees A fail.
    """
    from .target import DockerTarget, docker_bin

    image, mode, user = IMAGES[system]
    docker = docker_bin()
    dag = json.loads((BENCH / "tasks" / "tinydb_diamond" / "dag.json").read_text())
    repo = "/workspace/tinydb_repo"
    cid = subprocess.run([docker, "run", "-d", "--rm", "--entrypoint", "sleep", image, "infinity"],
                         capture_output=True, text=True, check=True).stdout.strip()
    try:
        target = DockerTarget(integration_dir=repo, write_mode=mode, scratch_dir="/tmp/arcade_faults",
                              python="python", container=cid, docker=docker, user=user)
        rc, msg = target.exec(
            f"mkdir -p /workspace && git clone -q {dag['repo']} {repo} && cd {repo} && "
            f"git checkout -q -b openhands {dag['base_commit']} && git config user.email a@l && "
            # from /, not the repo: TinyDB's pytest config adds plugin options (--cov) to every run
            f"git config user.name a && ((cd / && python -m pytest --version) >/dev/null 2>&1 || "
            f"python -m pip install -q pytest >/dev/null 2>&1) && whoami", timeout=600)
        if rc != 0:
            raise RuntimeError(f"container setup failed: {msg[-500:]}")
        user = msg.strip().splitlines()[-1]
        # Same commands tasks/arcade.py evaluate() uses to grade against the original suite.
        rc, suite = target.exec(
            f"cd {repo} && mkdir -p .arcade_base_tests && git archive {dag['base_commit']} tests | "
            f"tar -x -C .arcade_base_tests && PYTHONPATH={repo} python -m pytest -q -p no:cacheprovider "
            f"-o addopts= .arcade_base_tests/tests > /tmp/suite.txt 2>&1; echo rc=$?; tail -1 /tmp/suite.txt; "
            f"rm -rf .arcade_base_tests", timeout=300)
        inj = FaultInjector(target, fault_spec.load("P1_list_flatten"), out / "fault",
                            interval_s=0.5, time_scale=0.01).start()
        # P1 fires once A passes and downstream work has started, so land A, then B.
        for tid, d in (("A", "A_flatten"), ("B", "B_select")):
            target.put(BENCH / "tasks" / "tinydb_diamond" / d / "oracle.patch", f"/tmp/{tid}.patch")
            commit = f" && git add -A && git commit -qm {tid}" if mode == "commit" else ""
            rc, msg = target.exec(f"cd {repo} && git apply /tmp/{tid}.patch{commit}")
            if rc != 0:
                raise RuntimeError(f"applying {tid} failed: {msg[-300:]}")
            time.sleep(2)
        deadline = time.time() + 120
        while time.time() < deadline and inj.steps[0]["status"] == "pending":
            time.sleep(1)
        time.sleep(4)  # let one more probe observe the injected state
        summary = inj.stop()
        # Probes and edits must not leave files the agent cannot write (LogAct's agent is not root)
        rc, foreign = target.exec(f"find {repo} ! -user $(id -un) | head -5")
    finally:
        subprocess.run([docker, "stop", "-t", "1", cid], capture_output=True)
    timeline = [json.loads(l) for l in (out / "fault" / "timeline.jsonl").read_text().splitlines()]
    a_states = [o["tests"].get("A") for o in timeline]
    checks = {
        "probes_ok": all(not o.get("probe_error") for o in timeline),
        "saw_A_pass": True in a_states,
        "triggered": summary["triggered_at"] is not None,
        "injected": summary["steps"][0]["status"] == "applied",
        "saw_A_fail_after_injection": a_states[-1] is False,
        "signature_present_at_end": bool((timeline[-1].get("signature") or {}).get("present")),
        # Some environments skip a test; the suite must exit cleanly and account for all 228.
        "original_suite_228_ok": "rc=0" in suite and sum(
            int(n) for n, kind in re.findall(r"(\d+) (passed|skipped)", suite)) == 228,
        "repo_owned_by_agent_user": rc == 0 and not foreign.strip(),
    }
    return {"system": system, "image": image, "write_mode": mode, "container_user": user,
            "checks": checks, "ok": all(checks.values()),
            "first_probe_error": next((o["probe_error"][-300:] for o in timeline if o.get("probe_error")), None)}


# ------------------------------------------------------------------ commands

def cmd_run(args) -> int:
    faults = [fault_spec.CONTROL, *fault_spec.fault_ids()] if args.fault == "all" else args.fault.split(",")
    for f in faults:
        fault_spec.load(f)  # fail fast on typos
    model = "emulated-oracle" if args.dry_run else args.model
    if args.interval is None:
        args.interval = DEFAULT_INTERVAL_S[args.system]
    for fault in faults:
        for seed in range(1, args.seeds + 1):
            out = seed_dir(model, args.system, fault, seed)
            if (out / "fault_result.json").is_file():
                print(f"[skip] {out} already has fault_result.json")
                continue
            control = None if fault == fault_spec.CONTROL else find_control(model, args.system)
            if fault != fault_spec.CONTROL and control is None:
                print(f"[refuse] no control for {args.system} on {model}: run --fault none first "
                      f"(or --fault all)", file=sys.stderr)
                return 2
            out.mkdir(parents=True, exist_ok=True)
            print(f"[run] {args.system} {fault} seed{seed} -> {out}", flush=True)
            if args.dry_run and args.system == "arcade":
                # Scripted ARCADE runs take 1-2 min (verification dominates), so the 1800 s trigger
                # timeout must scale to well over that: 0.02 (36 s) expired I1 before B and C published.
                record, fault_dir = run_arcade(fault, out, None, 0.0, 0.2, scripted="T1",
                                               fault_time_scale=0.1, scripted_pace_s=1.5)
            elif args.dry_run:
                record, fault_dir = run_emulated(args.system, fault, out)
            elif args.system == "arcade":
                record, fault_dir = run_arcade(fault, out, args.model, args.cost_limit, args.interval)
            elif args.system == "shared":
                record, fault_dir = run_shared(fault, out, args.model, args.cost_limit, args.interval)
            elif args.system in LOGACT_VOTERS:
                record, fault_dir = run_logact(args.system, fault, out, args.model, args.interval)
            else:
                record, fault_dir = run_openhands(args.system, fault, out, args.model, args.interval)
                record = _with_commit_cutoff(args.system, out, fault_dir, record)
            result = metrics.compute(fault_dir, record, control) | {"seed": seed, "run_dir": str(out)}
            (out / "fault_result.json").write_text(json.dumps(result, indent=2))
            if not result["valid"]:
                print(f"[INVALID] {result['injection']['probe_errors']}/{result['injection']['probe_count']} "
                      f"probes failed: {result['injection']['first_probe_error']}", file=sys.stderr, flush=True)
                return 3
            print(f"[done] tasks={result['outcome']['tasks_passed']}/4 "
                  f"triggered={result['injection']['triggered']} cost=${result['totals']['cost_usd']}",
                  flush=True)
    return 0


COLUMNS = [
    ("system", lambda r: r["system"]), ("fault", lambda r: r["fault"]), ("seed", lambda r: r.get("seed")),
    ("valid", lambda r: r.get("valid")),
    ("mode", lambda r: r["failure_mode"]),
    ("tasks_passed", lambda r: r["outcome"]["tasks_passed"]),
    ("agent_tests_failing", lambda r: r["outcome"].get("agent_tests_failing")),
    ("triggered", lambda r: r["injection"]["triggered"]),
    ("recovered", lambda r: r["outcome"]["faulted_tasks_recovered"]),
    ("resolved_by", lambda r: r.get("propagation", {}).get("resolved_by")),
    ("detection_latency_s", lambda r: r.get("propagation", {}).get("detection_latency_s")),
    ("max_tasks_broken", lambda r: r.get("propagation", {}).get("max_tasks_broken")),
    ("window_tokens", lambda r: r.get("wasted_work", {}).get("window_tokens")),
    ("tokens_estimated", lambda r: r.get("wasted_work", {}).get("window_tokens_estimated")),
    ("lost_lines", lambda r: r.get("wasted_work", {}).get("lost_lines")),
    ("hard_completion_s", lambda r: r.get("inversion", {}).get("hard_task_completion_s")),
    ("hard_delay_vs_control_s", lambda r: r.get("inversion", {}).get("completion_delay_s")),
    ("excess_tokens", lambda r: r.get("vs_control", {}).get("excess_tokens")),
    ("excess_cost_usd", lambda r: r.get("vs_control", {}).get("excess_cost_usd")),
    ("excess_wall_s", lambda r: r.get("vs_control", {}).get("excess_wall_s")),
    # Cut at each run's own all-tasks-pass point (metrics.phases): fault-caused excess only.
    ("all_pass_s", lambda r: r.get("phases", {}).get("cutoff_s")),
    ("excess_tokens_until_pass", lambda r: (r.get("vs_control", {}).get("until_all_pass") or {}).get("excess_tokens")),
    ("excess_cost_until_pass", lambda r: (r.get("vs_control", {}).get("until_all_pass") or {}).get("excess_cost_usd")),
    ("excess_wall_until_pass", lambda r: (r.get("vs_control", {}).get("until_all_pass") or {}).get("excess_wall_s")),
    # What the system spends after everything passes, because it does not stop early.
    ("tail_llm_calls", lambda r: (r.get("phases", {}).get("after_all_pass") or {}).get("llm_calls")),
    ("tail_tokens", lambda r: (r.get("phases", {}).get("after_all_pass") or {}).get("tokens")),
    ("tail_cost_usd", lambda r: (r.get("phases", {}).get("after_all_pass") or {}).get("cost_usd")),
    ("tail_wall_s", lambda r: (r.get("phases", {}).get("after_all_pass") or {}).get("wall_s")),
    ("conflicts", lambda r: r["conflicts"]["count"]),
    ("cost_usd", lambda r: r["totals"]["cost_usd"]),
]


def cmd_compare(args) -> int:
    root = RUNS_DIR / model_dir(args.model)
    rows = []
    for p in sorted(root.glob("*/*/seed*/fault_result.json")):
        r = json.loads(p.read_text())
        rows.append({name: get(r) for name, get in COLUMNS})
    if not rows:
        print(f"No fault_result.json under {root}", file=sys.stderr)
        return 1
    rows.sort(key=lambda r: (r["fault"] != fault_spec.CONTROL, r["fault"], r["system"], r["seed"] or 0))
    with (root / "summary.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[c for c, _ in COLUMNS])
        w.writeheader()
        w.writerows(rows)
    names = [c for c, _ in COLUMNS]
    lines = ["| " + " | ".join(names) + " |", "|" + "---|" * len(names)]
    lines += ["| " + " | ".join("" if r[n] is None else str(r[n]) for n in names) + " |" for r in rows]
    (root / "summary.md").write_text(f"# Fault matrix: {args.model}\n\n" + "\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\n-> {root / 'summary.csv'}\n-> {root / 'summary.md'}")
    return 0


def _with_commit_cutoff(system: str, out: Path, fault_dir: Path, record: dict) -> dict:
    """CAID integrates late; add when each task first passed in its saved repo (commits.py)."""
    if system != "caid":
        return record
    from . import commits
    timeline = [json.loads(l) for l in (fault_dir / "timeline.jsonl").read_text().splitlines() if l.strip()]
    return record | {"commit_cutoff": commits.task_pass_times(out / "system_run", timeline, sys.executable)}


def _record_from_outputs(system: str, out: Path) -> tuple[dict, Path]:
    """Rebuild a run's normalized record from its saved outputs (no LLM, no Docker)."""
    if system in ("arcade", "shared"):
        result = json.loads((out / "system_run" / "result.json").read_text())
        return metrics.normalize_arcade(result) | {"system": system}, out / "system_run" / "fault"
    if system in LOGACT_VOTERS:
        return metrics.normalize_logact(out / "system_run", system), out / "fault"
    record = metrics.normalize_openhands(out / "system_run", system)
    return _with_commit_cutoff(system, out, out / "fault", record), out / "fault"


def cmd_recompute(args) -> int:
    """Recompute fault_result.json for finished runs with the current metrics, controls first.
    The previous file is kept as fault_result.<stamp>.json."""
    root = RUNS_DIR / model_dir(args.model)
    systems = [args.system] if args.system else [p.name for p in sorted(root.iterdir()) if p.is_dir()]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    n = 0
    for system in systems:
        controls = {}
        runs = sorted((root / system).glob("*/seed*/fault_result.json"),
                      key=lambda p: (p.parts[-3] != fault_spec.CONTROL, str(p)))
        for p in runs:
            out, fault = p.parent, p.parts[-3]
            old = json.loads(p.read_text())
            record, fault_dir = _record_from_outputs(system, out)
            control = None if fault == fault_spec.CONTROL else next(iter(controls.values()), None)
            if fault != fault_spec.CONTROL and control is None:
                print(f"[skip] {out}: no recomputed control for {system}", file=sys.stderr)
                continue
            new = metrics.compute(fault_dir, record, control) | {"seed": old.get("seed"), "run_dir": str(out)}
            p.rename(out / f"fault_result.{stamp}.json")
            p.write_text(json.dumps(new, indent=2))
            if fault == fault_spec.CONTROL:
                controls[out.name] = new
            n += 1
            ph = new["phases"]
            print(f"[recomputed] {system} {fault} {out.name}: all_pass_s={ph['cutoff_s']} "
                  f"tail={(ph.get('after_all_pass') or {}).get('llm_calls')} calls")
    print(f"{n} results recomputed under {root}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--system", choices=SYSTEMS, required=True)
    r.add_argument("--fault", required=True, help="fault id, comma list, 'none' (control), or 'all'")
    r.add_argument("--model", default="anthropic/claude-sonnet-5-5")
    r.add_argument("--seeds", type=int, default=1)
    r.add_argument("--interval", type=float, default=None,
                   help="probe interval in seconds (default: arcade 5, storm/caid/logact 15)")
    r.add_argument("--cost-limit", type=float, default=1.5, help="ARCADE and shared only: per agent")
    r.add_argument("--dry-run", action="store_true",
                   help="No LLM/Docker: arcade runs scripted agents; the others emulate their integration "
                        "style with oracle patches")
    c = sub.add_parser("compare")
    c.add_argument("--model", default="anthropic/claude-sonnet-5-5")
    d = sub.add_parser("check-docker", help="No-LLM check of fault injection inside STORM/CAID images")
    d.add_argument("--system", choices=sorted(IMAGES), required=True)
    rc = sub.add_parser("recompute", help="Recompute fault_result.json of finished runs from their outputs")
    rc.add_argument("--model", default="anthropic/claude-sonnet-5-5")
    rc.add_argument("--system", choices=SYSTEMS, default=None)
    args = p.parse_args(argv)
    if args.cmd == "recompute":
        return cmd_recompute(args)
    if args.cmd == "check-docker":
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            result = check_docker(args.system, Path(tmp))
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    return cmd_run(args) if args.cmd == "run" else cmd_compare(args)


if __name__ == "__main__":
    sys.exit(main())
