"""Connects the recovery controller to the Part 1 tracker (``arcade_bench.tracker``).

In ``run_parallel``, Part 1's ``AgentTracker`` is the single source of state events for the Part 2 manager.
The arcade mode keeps it that way. The tracker classifies the agent's own commands as it always does,
and :class:`TrackerBridge` adds what only Part 3 knows. It uses nothing but the tracker's public interface.

* **Waits.** A pull blocked on a producer, a hold behind an upstream fix, and a *parked* agent all become
  ``tracker.waiting_on_agent(...)`` intervals, which the manager sees as ``waiting_agent``. A parked agent
  has submitted, but recovery may still reopen its task.
* **Done.** ``tracker.finish()`` is terminal, so it is called only when the controller lets the agent
  exit, which happens when the whole run is quiescent.
* **Foreign file changes.** A pull merges another agent's code into the worktree, and a rollback restores
  files. Neither is a command of the agent's own. ``WorkspaceObserver`` reports each change to the next
  command that finishes, so the bridge immediately *absorbs* these changes in an observation window of its
  own (``observer.begin()`` / ``observer.end()``). They are recorded here as ``external`` instead of being
  counted as the agent's lines and complexity.

``arcade-publish`` and ``arcade-pull`` are handled before the tracked environment and are therefore not
in Part 1's ``commands`` count. They do appear in the harness's command list, flagged ``"arcade": true``.
"""

from __future__ import annotations

import threading
from collections import defaultdict

WAITING = ("pulling", "held", "parked")


class TrackerBridge:
    def __init__(self, trackers: dict) -> None:
        self.trackers = trackers
        self.external: dict[str, list[dict]] = defaultdict(list)
        self._waits: dict[str, object] = {}
        self._lock = threading.Lock()

    # ---- controller.on_state ----------------------------------------------------------------
    def __call__(self, agent_id: str, state: str, details: dict) -> None:
        tracker = self.trackers[agent_id]
        with self._lock:
            if state in WAITING:
                self._leave(agent_id)
                wait = tracker.waiting_on_agent(str(details.get("waiting_on_agent", "")),
                                                reason=str(details.get("reason", state)))
                wait.__enter__()
                self._waits[agent_id] = wait
            elif state == "running":
                self._leave(agent_id)
            elif state == "exited":
                self._waits.pop(agent_id, None)  # finish() ends the wait itself
                tracker.finish(exit_status=str(details.get("exit_status", "")), error=details.get("error"))

    def _leave(self, agent_id: str) -> None:
        wait = self._waits.pop(agent_id, None)
        if wait is not None:
            wait.__exit__(None, None, None)

    # ---- controller.on_files_changed --------------------------------------------------------
    def absorb(self, agent_id: str, reason: str) -> dict:
        """Take in the worktree changes a pull or restore just made, without attributing them to a command."""
        observer = self.trackers[agent_id].observer
        if observer is None:
            return {}
        changes, _ = observer.end(observer.begin())
        if changes:
            self.external[agent_id].append({"reason": reason, "files": changes})
        return changes

    def external_summary(self, agent_id: str) -> dict:
        entries = self.external.get(agent_id, [])
        totals: dict[str, dict[str, int]] = {}
        for entry in entries:
            for change in entry["files"].values():
                t = totals.setdefault(entry["reason"], {"added": 0, "deleted": 0})
                t["added"] += change["added"]
                t["deleted"] += change["deleted"]
        return {"events": len(entries), "lines_by_reason": totals}
