"""RecoveryController with real mini-swe-agent agents (scripted, zero cost) on TinyDB worktrees."""

import threading

import pytest
from minisweagent.models.test_models import DeterministicToolcallModel

from arcade_bench import TESTBED
from arcade_bench.agent import build_agent
from arcade_bench.manager import AgentManager
from arcade_bench.recovery.controller import RecoveryController
from arcade_bench.recovery.events import Fault, FaultKind
from arcade_bench.recovery.scripted import BAD_SEP, GOOD_SEP, ScriptedToolcallModel, _replace
from arcade_bench.recovery.tracking import TrackerBridge
from arcade_bench.recovery.verify import HiddenTestVerifier
from arcade_bench.run_parallel import RecordingEnvironment
from arcade_bench.scripted import SUBMIT, _turn
from arcade_bench.tasks import grade
from arcade_bench.tracker import AgentTracker

pytestmark = pytest.mark.testbed


def make_controller(tmp_path, ts, **kw):
    deps = {tid: task.deps for tid, task in ts.tasks.items()}
    manager = AgentManager(deps, assignments={tid: tid for tid in deps}, version_readiness=True)
    return RecoveryController(tmp_path / "run", TESTBED, ts.base_commit,
                              manager=manager, run_id=f"test-{tmp_path.name}", **kw)


def one_shot_crash(at_step: int):
    fired = []

    def hook(agent, step):
        if step == at_step and not fired:
            fired.append(step)
            raise RuntimeError("simulated API failure")

    return hook


def test_crash_restores_latest_checkpoint_without_retracting_the_publish(tmp_path, ts, worktrees):
    wd = worktrees("A")
    patch = ts.tasks["A"].dir / "oracle.patch"
    model = ScriptedToolcallModel([("Implement.", f"git apply {patch}"), ("Share.", "arcade-publish"),
                                   ("Test.", "python -m pytest -q -o addopts= tests | tail -1")])
    agent = build_agent(wd, model=model, trajectory_path=tmp_path / "A.json")
    ctl = make_controller(tmp_path, ts)
    try:
        ctl.attach("A", agent, wd)
        agent.step_hooks.append(one_shot_crash(at_step=2))  # after the controller's step-2 checkpoint
        result = ctl.run_agent("A", "implement flatten")

        stats = ctl.summary()["agents"]["A"]
        assert result["exit_status"] == "Submitted"
        assert stats["crashes"] == 1 and stats["rollbacks"] == 1 and stats["notices"] == ["crash"]
        plan = ctl.records[0]["plan"]
        assert plan["fault"]["kind"] == "crash" and list(plan["targets"]) == ["A"] and plan["blocked"] == []
        assert ctl.latest_versions() == {"A": "A@v1"}  # the checkpoint was after the publish: no cascade
        assert any(isinstance(e, Fault) and e.kind is FaultKind.CRASH for e in ctl.log.events)
        assert grade(ts, "A", wd)["pass"]
    finally:
        ctl.cleanup_refs()


def test_reopening_a_submitted_toolcall_conversation_closes_the_dangling_call(tmp_path, ts, worktrees):
    wd = worktrees("A")
    agent = build_agent(wd, model=DeterministicToolcallModel(outputs=[_turn(0, "Done.", SUBMIT)]),
                        trajectory_path=tmp_path / "A.json")
    agent.run("anything")
    assert agent.messages[-1]["role"] == "exit"
    RecoveryController._reopen_if_exited(agent)
    last = agent.messages[-1]
    assert last["role"] == "tool" and last["tool_call_id"] == "call_0"


def test_fault_found_after_submission_reopens_the_task_and_verifies_its_fix(tmp_path, ts, worktrees, monkeypatch):
    wd = worktrees("A")
    patch = ts.tasks["A"].dir / "oracle.patch"
    model = ScriptedToolcallModel(
        [("Implement.", f"git apply {patch}"), ("Break it.", _replace("tinydb/utils.py", GOOD_SEP, BAD_SEP)),
         ("Share.", "arcade-publish")],
        {"fix_forward": [("Fix.", _replace("tinydb/utils.py", BAD_SEP, GOOD_SEP)), ("Share.", "arcade-publish")]},
    )
    agent = build_agent(wd, model=model, trajectory_path=tmp_path / "A.json")
    verifier = HiddenTestVerifier(ts, tmp_path / "verify", check={"A"})
    ctl = make_controller(tmp_path, ts, verifier=verifier)
    submitted = threading.Event()
    tracker = AgentTracker("A", "A", sink=ctl.manager.ingest)
    bridge = TrackerBridge({"A": tracker})
    verify = verifier.verify

    def on_state(agent_id, state, details):
        bridge(agent_id, state, details)
        if state == "parked":
            assert ctl.manager.snapshot()["tasks"]["A"]["status"] == "completed"
            submitted.set()

    def verify_after_submit(*args, **kwargs):
        assert submitted.wait(30)
        return verify(*args, **kwargs)

    ctl.on_state = on_state
    monkeypatch.setattr(verifier, "verify", verify_after_submit)
    try:
        ctl.attach("A", agent, wd)
        ctl.run_agent("A", "implement flatten")
        ctl.stop()
        assert [(h["version"], h["pass"]) for h in verifier.history] == [("A@v1", False), ("A@v2", True)]
        assert ctl.log.blocked == {"A@v1"} and ctl.latest_versions() == {"A": "A@v2"}
        assert ctl.summary()["agents"]["A"]["notices"] == ["fix_forward"]
        assert not tracker.errors
        decisions = ctl.manager.snapshot()["decisions"]
        relevant = [d["kind"] for d in decisions if d["kind"] in {
            "task_finished", "task_reopened", "sharing_paused", "sharing_resumed",
        }]
        assert relevant[:3] == ["task_finished", "sharing_paused", "task_reopened"]
        assert relevant.count("task_finished") == 2 and relevant.count("sharing_resumed") == 1
        assert grade(ts, "A", wd)["pass"]
    finally:
        ctl.stop()
        ctl.cleanup_refs()


def test_blocking_pull_waits_for_the_producer_and_gives_up_if_it_never_publishes(tmp_path, ts, worktrees):
    wa, wb = worktrees("A"), worktrees("B")
    a = build_agent(wa, model=ScriptedToolcallModel([("Think.", "sleep 0.5")]), trajectory_path=tmp_path / "A.json")
    b = build_agent(wb, model=ScriptedToolcallModel([("Need A.", "arcade-pull A")]), trajectory_path=tmp_path / "B.json")
    b.env = RecordingEnvironment(agent=b, **b.env.config.model_dump())
    ctl = make_controller(tmp_path, ts)
    try:
        ctl.attach("A", a, wa)
        ctl.attach("B", b, wb)
        threads = [threading.Thread(target=ctl.run_agent, args=(x, "task")) for x in "AB"]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads)
        pull = next(c for c in b.env.commands if c["command"] == "arcade-pull A")
        assert pull["arcade"] and pull["returncode"] == 1 and "No version of A" in pull["output_tail"]
        assert ctl.summary()["agents"]["B"]["wait_s"]["pulling"] > 0.2
        assert ctl.log.pulls() == []
    finally:
        ctl.cleanup_refs()


def test_crash_before_any_checkpoint_exits_instead_of_hanging_the_run(tmp_path, ts, worktrees):
    wd = worktrees("A")
    agent = build_agent(wd, model=ScriptedToolcallModel([("Think.", "true")]), trajectory_path=tmp_path / "A.json")
    ctl = make_controller(tmp_path, ts)
    try:
        ctl.attach("A", agent, wd)
        agent.step_hooks.insert(0, one_shot_crash(at_step=0))  # runs before the controller's first checkpoint
        with pytest.raises(RuntimeError, match="simulated"):
            ctl.run_agent("A", "task")
        assert ctl.slots["A"].state == "exited" and ctl.quiescent()
    finally:
        ctl.cleanup_refs()
