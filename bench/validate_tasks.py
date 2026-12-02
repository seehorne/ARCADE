"""Sanity-check a task set: each hidden test must fail before its oracle patch and pass after.

Usage: .venv/bin/python bench/validate_tasks.py [taskset]
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from arcade_bench.tasks import TaskSet, apply_patches, grade, prepare_workspace, remove_worktree


def main(name: str = "tinydb_diamond") -> int:
    ts = TaskSet.load(name)
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        for tid in ts.topo_order():
            wd = prepare_workspace(ts, tid, Path(tmp) / tid, deps="oracle")
            try:
                before = grade(ts, tid, wd)
                apply_patches(wd, [ts.tasks[tid].dir / "oracle.patch"], f"oracle {tid}")
                after = grade(ts, tid, wd)
            finally:
                remove_worktree(wd)
            good = (not before["hidden"]["ok"]) and before["regression"]["ok"] and after["pass"]
            ok &= good
            print(f"{tid}: before hidden_ok={before['hidden']['ok']} regression_ok={before['regression']['ok']} | "
                  f"after pass={after['pass']} ({after['hidden']['passed']} hidden, "
                  f"{after['regression']['passed']} regression) -> {'OK' if good else 'BAD'}")
    return 0 if (ok and validate_faults(ts)) else 1


def validate_faults(ts: TaskSet) -> bool:
    """Each fault's steps, applied cumulatively to the oracle end state, must produce exactly its
    contract's pass/fail set after every step, with the original suite still passing."""
    from arcade_faults import spec as fault_spec
    from arcade_faults.repo_ops import apply_action

    root = ts.tasks["A"].dir.parent
    if not (root / "faults").is_dir():
        return True
    final = ts.tasks["D"]
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        for fid in fault_spec.fault_ids(ts.name):
            spec = fault_spec.load(fid, ts.name)
            expected_steps = spec.contract.get("after_steps", [])
            if len(expected_steps) != len(spec.steps):
                print(f"{fid}: contract has {len(expected_steps)} entries for {len(spec.steps)} steps -> BAD")
                ok = False
                continue
            wd = prepare_workspace(ts, "D", Path(tmp) / fid, deps="oracle")
            try:
                apply_patches(wd, [final.dir / "oracle.patch"], "oracle D")
                for i, (step, expected) in enumerate(zip(spec.steps, expected_steps)):
                    status = apply_action(wd, step["action"])["status"]
                    grades = {tid: grade(ts, tid, wd) for tid in ts.topo_order()}
                    got = {tid: g["hidden"]["ok"] for tid, g in grades.items()}
                    regression = all(g["regression"]["ok"] for g in grades.values())
                    good = status == "applied" and got == expected and regression
                    ok &= good
                    print(f"{fid} step {i} ({step.get('label', '')}): {status}, hidden={got}, "
                          f"regression_ok={regression} -> {'OK' if good else 'BAD (expected ' + str(expected) + ')'}")
            finally:
                remove_worktree(wd)
    return ok


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
