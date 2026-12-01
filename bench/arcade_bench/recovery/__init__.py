"""ARCADE Part 3: dependency-aware checkpointing, rollback and crash recovery.

Pure core (no harness dependencies):
    events, log    the publish / pull / checkpoint / fault record, with timeline retraction
    planner        greatest-consistent-cut rollback planning (``plan_semantic``, ``plan_crash``)
    baselines      the alternative recovery strategies used for comparison

Harness integration:
    checkpoint     git-backed worktree checkpoints (run-scoped refs)
    exchange       versioned publish / pull between isolated worktrees (three-way merge)
    environment    the ``arcade-publish`` / ``arcade-pull <TASK>`` commands
    controller     the runtime: step-hook checkpoints, recovery, blocking pulls, parking, crashes
    verify         hidden-test verification of published versions, with upstream blame
    snapshot_adapter  reads the Part 2 manager snapshot (task-level view)
    tracking       connects recovery to the Part 1 tracker (waits, done, absorbing pulled/restored files)
    run_arcade     the ``arcade`` mode next to the isolated / shared baselines
    scripted       zero-cost scripted scenarios on TinyDB

See ``bench/RECOVERY.md``.
"""

from .events import Checkpoint, Fault, FaultKind, Publish, Pull, RollbackPlan
from .log import EventLog
from .planner import FIX_FORWARD, ROLLBACK, plan_crash, plan_semantic

__all__ = ["Checkpoint", "EventLog", "FIX_FORWARD", "Fault", "FaultKind", "Publish", "Pull", "ROLLBACK",
           "RollbackPlan", "plan_crash", "plan_semantic"]
