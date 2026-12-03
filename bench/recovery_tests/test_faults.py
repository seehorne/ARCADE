"""Fault and crash injection: mutations, triggers, and one-shot persistence."""

import subprocess

import pytest

from arcade_bench.recovery.faults import CrashInjector, FaultInjector, drop_empty_mappings, drop_separator

pytestmark = pytest.mark.testbed

ODD_FLATTEN = '''
def flatten(doc, sep='.'):
    out = {}
    def walk(prefix, value):
        for k, v in value.items():
            key = "%s%s%s" % (prefix, sep, k) if prefix else str(k)
            if isinstance(v, dict) and len(v) > 0:
                walk(key, v)
            else:
                out[key] = v
    walk('', doc)
    return out
'''


def load(src):
    ns = {}
    exec(compile(src, "utils", "exec"), ns)
    return ns["flatten"]


def oracle_utils(ts, wd):
    subprocess.run(["git", "apply", str(ts.tasks["A"].dir / "oracle.patch")], cwd=wd, check=True)
    return (wd / "tinydb" / "utils.py").read_text()


def test_mutations_edit_the_oracle_precisely(ts, worktrees):
    src = oracle_utils(ts, worktrees("A"))
    assert "_arcade_original_flatten" not in drop_separator(src)
    assert load(drop_separator(src))({"a": {"b": 1}}) == {"ab": 1}
    assert load(drop_empty_mappings(src))({"a": {}, "b": {"c": 1}}) == {"b.c": 1}


def test_mutations_fall_back_to_a_wrapper_for_unknown_code():
    for mutation, doc, expected in ((drop_separator, {"a": {"b": 1}}, {"ab": 1}),
                                    (drop_empty_mappings, {"a": {}, "b": 2}, {"b": 2})):
        new = mutation(ODD_FLATTEN)
        assert "_arcade_original_flatten" in new and load(new)(doc) == expected
    assert drop_separator("x = 1\n") is None  # nothing to break yet


def test_fault_fires_once_at_the_nth_publish_and_remembers_it(tmp_path, ts, worktrees):
    wd = worktrees("A")
    oracle_utils(ts, wd)
    state = tmp_path / "fault.json"
    inj = FaultInjector(state_file=state, agent="A", mutation="drop_separator", at_publish=2)
    assert not inj.before_publish("A", 1, wd) and not inj.before_publish("B", 2, wd)
    assert inj.before_publish("A", 2, wd) and inj.record["trigger"] == "publish 2"
    assert not inj.before_publish("A", 2, wd)  # one shot
    again = FaultInjector(state_file=state, agent="A", mutation="drop_separator", at_publish=2)
    assert again.fired  # a replay or a resumed process does not inject twice


def test_step_trigger_waits_for_the_function_then_fires(ts, worktrees):
    wd = worktrees("A")
    hook = FaultInjector(agent="A", mutation="drop_separator", after_steps=1).step_hook(wd)
    hook(None, 0)  # flatten does not exist yet
    oracle_utils(ts, wd)
    hook(None, 1)  # exists; one more step to go
    assert "{sep}" in (wd / "tinydb" / "utils.py").read_text()
    hook(None, 2)
    assert "{sep}" not in (wd / "tinydb" / "utils.py").read_text()


def test_crash_injector_raises_once_even_across_processes(tmp_path):
    state = tmp_path / "crash.json"
    crash = CrashInjector(state_file=state, agent="B", at_step=3)
    crash.hook(None, 2)
    with pytest.raises(RuntimeError, match="injected crash"):
        crash.hook(None, 3)
    CrashInjector(state_file=state, agent="B", at_step=3).hook(None, 3)  # already fired: no-op
