"""Load fault specs from tasks/<taskset>/faults/<id>/fault.json.

Trigger grammar (evaluated each tick against the latest observation):
    {"all": [cond, ...]} | {"any": [cond, ...]} | cond
    cond: {"task_passes": "A"}  {"task_fails": "D"}
          {"symbol_present": {"file": ..., "name": "Table.summary"}}   (any agent-visible tree)
          {"activity": {"file": ..., "min_added_lines": 10}}          (max over agent-visible trees)
Steps are scheduled by progress, not the clock: step k fires once `after_progress` progress events
(changes to the integration point's code by the system, not the injector) have happened since
step k-1 (or since trigger + delay_s), or after `max_wait_s` seconds as a fallback (0 = no
fallback). An action whose anchor is missing is retried each tick until step_timeout_s, then
recorded as skipped.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import TASKS_DIR

CONTROL = "none"


@dataclass
class FaultSpec:
    id: str
    failure_mode: str
    description: str
    trigger: dict | None
    delay_s: float = 0.0
    timeout_s: float = 1800.0
    step_timeout_s: float = 300.0
    steps: list[dict] = field(default_factory=list)
    signature: dict | None = None
    faulted_tasks: list[str] = field(default_factory=list)
    hard_tasks: list[str] = field(default_factory=list)
    contract: dict = field(default_factory=dict)
    dir: Path | None = None

    @property
    def is_control(self) -> bool:
        return self.id == CONTROL

    def conditions(self, node=None) -> list[dict]:
        """Flat list of leaf conditions (what the injector must observe)."""
        node = self.trigger if node is None else node
        if not node:
            return []
        if "all" in node or "any" in node:
            return [c for child in node.get("all", node.get("any")) for c in self.conditions(child)]
        return [node]


def fault_ids(taskset: str = "tinydb_diamond") -> list[str]:
    root = TASKS_DIR / taskset / "faults"
    return sorted(p.name for p in root.iterdir() if (p / "fault.json").is_file())


def load(fault_id: str, taskset: str = "tinydb_diamond") -> FaultSpec:
    if fault_id == CONTROL:
        return FaultSpec(id=CONTROL, failure_mode="control", description="No fault; probes only.",
                         trigger=None)
    d = TASKS_DIR / taskset / "faults" / fault_id
    raw = json.loads((d / "fault.json").read_text())
    if raw["id"] != fault_id:
        raise ValueError(f"{d}/fault.json has id {raw['id']!r}")
    steps = []
    for step in raw["steps"]:
        action = dict(step["action"])
        if "source" in action:  # inline the replacement code so repo_ops needs no file access
            action["source"] = (d / action["source"]).read_text()
        steps.append({**step, "action": action})
    signature = raw.get("signature")
    if signature:
        from .repo_ops import ast_fingerprint
        source = (d / signature["source"]).read_text()
        signature = {**signature, "fingerprint": ast_fingerprint(source, signature["name"].split(".")[-1])}
    return FaultSpec(
        id=raw["id"], failure_mode=raw["failure_mode"], description=raw["description"],
        trigger=raw["trigger"], delay_s=raw.get("delay_s", 0.0),
        timeout_s=raw.get("timeout_s", 1800.0), step_timeout_s=raw.get("step_timeout_s", 300.0),
        steps=steps, signature=signature, faulted_tasks=raw.get("faulted_tasks", []),
        hard_tasks=raw.get("hard_tasks", []), contract=raw.get("contract", {}), dir=d,
    )
