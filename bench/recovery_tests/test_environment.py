"""The arcade-publish / arcade-pull command surface (no testbed needed)."""

from types import SimpleNamespace

from arcade_bench.recovery.environment import ExchangeEnvironment


class FakeController:
    def __init__(self):
        self.calls = []
        self.slots = {"B": SimpleNamespace(agent=SimpleNamespace(step_log=[]))}

    def publish(self, agent_id):
        self.calls.append(("publish", agent_id))
        return {"output": "Published B@v1.\n", "returncode": 0, "exception_info": ""}

    def pull(self, agent_id, producer):
        self.calls.append(("pull", agent_id, producer))
        return {"output": f"Pulled {producer}@v1.\n", "returncode": 0, "exception_info": ""}, ["tinydb/utils.py"]


class FakeInner:
    def __init__(self):
        self.commands, self.executed = [], []

    def execute(self, action, cwd="", *, timeout=None):
        self.executed.append(action["command"])
        return {"output": "", "returncode": 0, "exception_info": ""}


def make():
    ctl, inner = FakeController(), FakeInner()
    return ExchangeEnvironment(inner, ctl, "B"), ctl, inner


def test_commands_are_routed_and_recorded_like_other_commands():
    env, ctl, inner = make()
    assert env.execute({"command": "arcade-pull A"})["returncode"] == 0
    assert env.execute({"command": "arcade-publish"})["returncode"] == 0
    env.execute({"command": "ls"})
    assert ctl.calls == [("pull", "B", "A"), ("publish", "B")]
    assert inner.executed == ["ls"]
    assert [c["command"] for c in inner.commands] == ["arcade-pull A", "arcade-publish"]
    assert inner.commands[0]["changed_source_files"] == ["tinydb/utils.py"] and inner.commands[0]["arcade"]


def test_combined_or_malformed_commands_are_rejected_with_a_hint():
    env, ctl, inner = make()
    for command in ["cd /repo && arcade-pull A", "arcade-pull", "arcade-pull A B", "arcade-publish now"]:
        out = env.execute({"command": command})
        assert out["returncode"] == 2, command
    assert ctl.calls == [] and inner.executed == []
    assert "of their own" in env.execute({"command": "cd x; arcade-publish"})["output"]
