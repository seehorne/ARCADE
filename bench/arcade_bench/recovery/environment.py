"""Gives agents the two ARCADE commands by wrapping their environment.

``arcade-publish`` and ``arcade-pull <TASK>`` look like ordinary bash commands to the model, so they
work with both tool-calling and text-based models. They are handled in-process by the controller. Every
other command goes to the wrapped environment unchanged. That environment is ``RecordingEnvironment`` in
the parallel harness, and intercepted commands are added to its ``commands`` list in the same format, so
the harness's command metrics still cover everything.
"""

from __future__ import annotations

import shlex
import time

PUBLISH = "arcade-publish"
PULL = "arcade-pull"


class ExchangeEnvironment:
    def __init__(self, inner, controller, agent_id: str) -> None:
        self.inner = inner
        self.controller = controller
        self.agent_id = agent_id

    def __getattr__(self, name):  # config, commands, get_template_vars, serialize, ...
        return getattr(self.inner, name)

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict:
        command = action.get("command", "").strip()
        if PUBLISH not in command and PULL not in command:
            return self.inner.execute(action, cwd, timeout=timeout)
        start, clock = time.time(), time.perf_counter()
        changed: list[str] = []
        try:
            words = shlex.split(command)
        except ValueError as exc:
            words, output = [], _obs(f"Could not parse the command: {exc}", 2)
        if words and words[0] not in (PUBLISH, PULL):
            words, output = [], _obs(f"Run `{PUBLISH}` and `{PULL} <TASK>` as commands of their own, "
                                     "not combined with other commands.", 2)
        if words and words[0] == PUBLISH:
            output = (self.controller.publish(self.agent_id) if len(words) == 1
                      else _obs(f"`{PUBLISH}` takes no arguments; it publishes your whole workspace.", 2))
        elif words:
            if len(words) != 2:
                output = _obs(f"Usage: {PULL} <TASK>, for example `{PULL} A`.", 2)
            else:
                output, changed = self.controller.pull(self.agent_id, words[1])
        commands = getattr(self.inner, "commands", None)
        if commands is not None:
            commands.append({
                "step": len(getattr(self.controller.slots[self.agent_id].agent, "step_log", [])),
                "command": command, "started_at": start, "finished_at": time.time(),
                "wall_time_s": round(time.perf_counter() - clock, 6),
                "returncode": output["returncode"], "exception_info": output["exception_info"],
                "output_tail": output["output"][-4000:], "changed_source_files": sorted(changed),
                "arcade": True,
            })
        return output


def _obs(text: str, returncode: int = 0) -> dict:
    return {"output": text.rstrip() + "\n", "returncode": returncode, "exception_info": ""}
