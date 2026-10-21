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
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
