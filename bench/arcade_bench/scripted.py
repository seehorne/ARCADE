"""Scripted (no-LLM) agents that drive the real mini-swe-agent loop.

oracle_model: applies the task's oracle patch, runs the tests, submits. Used to smoke-test
the harness end to end at zero cost and as an upper-bound baseline.
"""

import json
import shlex
import time
from pathlib import Path

from minisweagent.models.test_models import DeterministicToolcallModel

from .tasks import TaskSet

SUBMIT = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"


def _turn(i: int, thought: str, command: str) -> dict:
    call_id = f"call_{i}"
    return {
        "role": "assistant",
        "content": thought,
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": "bash", "arguments": json.dumps({"command": command})}}],
        "extra": {
            "actions": [{"command": command, "tool_call_id": call_id}],
            "cost": 0.0,
            "timestamp": time.time(),
            # Fake usage so token accounting is exercised; scripted agents spend nothing real.
            "response": {"usage": {"prompt_tokens": 0, "completion_tokens": 0}},
        },
    }


def scripted_model(commands: list[tuple[str, str]]) -> DeterministicToolcallModel:
    turns = [_turn(i, t, c) for i, (t, c) in enumerate(commands)]
    turns.append(_turn(len(turns), "Done.", SUBMIT))
    return DeterministicToolcallModel(outputs=turns, cost_per_call=0.0)


def oracle_model(patch_path) -> DeterministicToolcallModel:
    return scripted_model([
        ("Apply the reference solution.", f"git apply {patch_path}"),
        ("Check the suite still passes.", "python -m pytest -q -o addopts= tests | tail -1"),
    ])


def parallel_oracle_models(ts: TaskSet, mode: str, coordination_dir: Path, pace_s: float = 0.0) -> dict:
    """Fixtures only: shared commands overlap but apply patches in dependency order.

    `pace_s` delays each shared-mode apply after the first, so fault-injection tests can
    observe intermediate integration states between tasks.
    """
    coordination_dir.mkdir(parents=True, exist_ok=True)
    models = {}
    previous = None
    for tid in ts.topo_order():
        if mode == "isolated":
            patches = [*ts.tasks[tid].oracle_setup, ts.tasks[tid].dir / "oracle.patch"]
            command = "sleep 0.2; " + " && ".join(
                f"git apply {shlex.quote(str(p))}" for p in patches
            )
        else:
            patch = (ts.tasks["D"].dir / "merge_BC.patch" if tid == "C"
                     else ts.tasks[tid].dir / "oracle.patch")
            wait = ""
            if previous is not None:
                code = (
                    "import time; from pathlib import Path; "
                    f"p=Path({str(coordination_dir / previous)!r}); deadline=time.monotonic()+15\n"
                    "while not p.exists():\n"
                    " if time.monotonic()>deadline: raise TimeoutError(str(p))\n"
                    " time.sleep(0.01)\n"
                )
                wait = f"python -c {shlex.quote(code)} && "
            command = (
                f"{wait}sleep {0.1 + (pace_s if previous is not None else 0)} && git apply {shlex.quote(str(patch))} && "
                f"touch {shlex.quote(str(coordination_dir / tid))}"
            )
        models[tid] = scripted_model([("Apply reference fixture solutions.", command)])
        previous = tid
    return models
