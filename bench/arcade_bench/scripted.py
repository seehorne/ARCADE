"""Scripted (no-LLM) agents that drive the real mini-swe-agent loop.

oracle_model: applies the task's oracle patch, runs the tests, submits. Used to smoke-test
the harness end to end at zero cost and as an upper-bound baseline.
"""

import json
import time

from minisweagent.models.test_models import DeterministicToolcallModel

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
