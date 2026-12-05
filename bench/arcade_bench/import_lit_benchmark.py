"""Convert a CAID, STORM, or LogAct arcade output dir into an ARCADE result.json under bench/runs/.

Usage: python -m arcade_bench.import_lit_benchmark <outputs/arcade/.../<params> dir> [--system caid|storm|logact]
(run from bench/, or with bench/ on PYTHONPATH)
"""

import argparse
import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from . import RUNS_DIR

SYSTEMS = ("caid", "storm", "logact")


def infer_system(out_dir: Path) -> str:
    # STORM lives at bench/STORM/STORM, LogAct at bench/logact_bench; CAID is a sibling checkout
    parts = out_dir.resolve().parts
    if "logact_bench" in parts:
        return "logact"
    return "storm" if "STORM" in parts else "caid"


def import_lit_benchmark(out_dir: Path, system: str | None = None) -> dict:
    out_dir = out_dir.resolve()
    system = system or infer_system(out_dir)
    report = json.loads((out_dir / "report.json").read_text())
    cost = json.loads((out_dir / "cost.json").read_text())
    runtime = out_dir / "runtime.txt"
    patch = out_dir / "patch.diff"
    logact = out_dir / "logact.json"
    # A variant (e.g. LogAct's voters-llm) separates configurations of the same system
    variant = report.get("variant")
    label = f"{system}-{variant}" if variant else system
    mode = f"{label}-single" if "single-agent" in out_dir.parts else f"{label}-multi"

    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{mode}-{report['taskset']}-{uuid.uuid4().hex[:6]}"
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if patch.is_file():
        shutil.copy(patch, run_dir / "agent.patch")

    total = cost.get("total", {})
    tasks = report["tasks"]
    record = {
        "run_id": run_id,
        "mode": mode,
        "system": system,
        "variant": variant,
        "taskset": report["taskset"],
        "task_id": "all",
        "deps_mode": "none",
        "model": cost.get("model"),
        "subagent_model": cost.get("subagent_model"),
        "agent_wall_time_s": float(runtime.read_text()) if runtime.is_file() else None,
        "tokens": {
            "input_tokens": total.get("prompt_tokens", 0),
            "output_tokens": total.get("completion_tokens", 0),
            "total_tokens": total.get("total_tokens", 0),
        },
        "cost_usd": round(total.get("cost", 0), 6),
        "test": tasks,
        "task_pass": {tid: t["pass"] for tid, t in tasks.items()},
        "n_pass": report["n_pass"],
        "pass": report["n_pass"] == report["n_tasks"],
        "cost_breakdown": {"manager": cost.get("manager"), "subagents": cost.get("subagents"),
                           "voter": cost.get("voter")},
        "logact": json.loads(logact.read_text())["totals"] if logact.is_file() else None,
        "source": str(out_dir),
        "artifacts": {"patch": "agent.patch" if patch.is_file() else None},
    }
    (run_dir / "result.json").write_text(json.dumps(record, indent=2))
    return record | {"run_dir": str(run_dir)}


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("out_dir", type=Path)
    p.add_argument("--system", choices=SYSTEMS, help="default: inferred from out_dir's path")
    args = p.parse_args()
    r = import_lit_benchmark(args.out_dir, args.system)
    passes = " ".join(f"{tid}={ok}" for tid, ok in r["task_pass"].items())
    print(f"[{r['mode']}] {passes} wall={r['agent_wall_time_s']}s "
          f"tokens in/out={r['tokens']['input_tokens']}/{r['tokens']['output_tokens']} cost=${r['cost_usd']:.2f}")
    print(f"-> {r['run_dir']}/result.json")


if __name__ == "__main__":
    main()
