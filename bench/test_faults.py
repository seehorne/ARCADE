"""Zero-cost fault-injection tests: actions, triggers, probes, both write modes, metrics."""

import json
from pathlib import Path

import pytest

from arcade_bench.run_parallel import run_parallel
from arcade_faults import metrics
from arcade_faults import spec as fault_spec
from arcade_faults.repo_ops import ACTIONS, ast_fingerprint
from arcade_faults.run import run_emulated

TABLE = '''from .utils import LRUCache, flatten


class Table:
    def count(self, cond):
        """Count."""
        return 1

    def clear_cache(self) -> None:
        """
        Clear the query cache.
        """
        self._query_cache.clear()

    def __len__(self):
        return 0

    def __iter__(self):
        yield from ()
'''


def _apply(kind, text, **action):
    return ACTIONS[kind](text, action)


def test_wrap_import_is_idempotent():
    out, status = _apply("wrap_import", TABLE, module=".utils")
    assert status == "applied"
    assert "from .utils import (\n    LRUCache,\n    flatten,\n)" in out
    assert _apply("wrap_import", out, module=".utils")[1] == "already_applied"
    assert _apply("wrap_import", TABLE, module=".missing")[1] == "anchor_missing"


def test_move_and_insert_methods_keep_class_valid():
    out, status = _apply("move_method", TABLE, cls="Table", name="clear_cache", after="__iter__")
    assert status == "applied"
    order = [l.strip() for l in out.splitlines() if l.strip().startswith("def ")]
    assert order == ["def count(self, cond):", "def __len__(self):", "def __iter__(self):",
                     "def clear_cache(self) -> None:"]
    assert _apply("move_method", out, cls="Table", name="clear_cache", after="__iter__")[1] == "already_applied"
    src = "def is_empty(self) -> bool:\n    return len(self) == 0\n"
    out2, status = _apply("insert_after", out, cls="Table", after="count", source=src)
    assert status == "applied" and "    def is_empty(self) -> bool:" in out2
    assert _apply("insert_after", out2, cls="Table", after="count", source=src)[1] == "already_applied"
    compile(out2, "table.py", "exec")


def test_replace_function_and_fingerprint():
    new = "def count(self, cond):\n    \"\"\"Different doc.\"\"\"\n    return 1\n"
    out, status = _apply("replace_function", TABLE, name="Table.count", source=new)
    assert status == "applied" and "Different doc." in out
    # Docstrings and formatting do not change the fingerprint; code does.
    assert ast_fingerprint(TABLE, "Table.count") == ast_fingerprint(out, "Table.count")
    assert ast_fingerprint(TABLE, "Table.count") != ast_fingerprint(TABLE, "Table.__len__")
    assert _apply("replace_function", TABLE, name="Table.nope", source=new)[1] == "anchor_missing"


def test_all_fault_specs_load_with_matching_contracts():
    ids = fault_spec.fault_ids()
    assert len(ids) == 6
    for fid in ids:
        s = fault_spec.load(fid)
        assert len(s.contract["after_steps"]) == len(s.steps)
        assert s.failure_mode in ("error_propagation", "wasted_compute", "priority_inversion")
        if s.signature:
            assert s.signature["fingerprint"]


def test_fault_requires_shared_mode(tmp_path):
    with pytest.raises(ValueError, match="integration point"):
        run_parallel("isolated", scripted=True, run_dir=tmp_path / "x", fault="P1_list_flatten")


def test_scripted_shared_run_with_propagating_fault(tmp_path):
    """Working-tree mode (ARCADE shared / STORM): fault lands after A, spreads to C and D."""
    run_dir = tmp_path / "p1"
    r = run_parallel("shared", scripted=True, run_dir=run_dir, fault="P1_list_flatten",
                     fault_interval_s=0.2, fault_time_scale=0.01, scripted_pace_s=5)
    assert {t: v["pass"] for t, v in r["final_tests"].items()} == {"A": False, "B": True, "C": False, "D": False}
    assert r["fault"]["steps"][0]["status"] == "applied"
    result = metrics.compute(run_dir / "fault", metrics.normalize_arcade(r))
    assert result["injection"]["triggered"]
    assert result["propagation"]["resolved"] is False
    assert {"A", "C", "D"} <= set(result["propagation"]["tasks_failing_while_faulty"])
    assert result["outcome"]["faulted_tasks_recovered"] is False
    assert result["timeline"]["completion_order"][0] == "A"


def test_emulated_commit_mode_overwrite_is_restored(tmp_path):
    """Commit mode (CAID): fault and restore are commits; the restore is attributed to the injector."""
    record, fault_dir = run_emulated("caid", "W1_overwrite", tmp_path)
    assert record["final"] == {"A": True, "B": True, "C": True, "D": True}
    result = metrics.compute(fault_dir, record)
    assert [s["status"] for s in result["injection"]["steps"]] == ["applied", "applied"]
    assert result["propagation"]["resolved_by"] == "injector"
    assert result["propagation"]["detection_latency_s"] > 0
    assert result["wasted_work"]["window_s"] > 0


def test_metrics_against_control_fixture(tmp_path):
    fault_dir = tmp_path / "fault"
    fault_dir.mkdir()
    (fault_dir / "spec.json").write_text(json.dumps({
        "id": "I1_churn_table", "failure_mode": "priority_inversion", "faulted_tasks": [],
        "hard_tasks": ["D"], "signature": None, "write_mode": "commit"}))
    (fault_dir / "injector.json").write_text(json.dumps({
        "t0": 100.0, "triggered_at": 110.0, "trigger_expired": False, "errors": [],
        "steps": [{"label": "chore", "status": "applied", "attempts": 1, "detail": "", "applied_at": 111.0}]}))
    rows = []
    for t, d_ok in [(100, False), (110, False), (120, False), (150, True), (160, True)]:
        rows.append({"t": t, "head": str(t), "tests": {"A": True, "B": True, "C": True, "D": d_ok},
                     "line_hashes": [], "signature": None})
    (fault_dir / "timeline.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    record = {"system": "x", "model": "m", "final": {"A": True, "B": True, "C": True, "D": True},
              "tokens_total": 1500, "cost_usd": 1.5, "wall_s": 60.0, "activity_estimated": True,
              "calls": [{"t": 105, "agent": "e1", "tokens": 100}, {"t": 130, "agent": "e1", "tokens": 200},
                        {"t": 155, "agent": "manager", "tokens": 300}],
              "conflicts": 2, "conflict_source": "test"}
    control = {"totals": {"tokens": 1000, "cost_usd": 1.0, "wall_s": 40.0},
               "outcome": {"tasks_passed": 4}, "timeline": {"first_pass_s": {"D": 30.0}},
               "phases": {"until_all_pass": {"tokens": 200, "cost_usd": 0.5, "wall_s": 30.0, "llm_calls": 1}}}
    r = metrics.compute(fault_dir, record, control)
    assert r["inversion"]["hard_task_completion_s"] == 50.0
    assert r["inversion"]["completion_delay_s"] == 20.0
    assert r["inversion"]["injections_while_hard_task_active"] == 1
    assert r["wasted_work"]["window_tokens"] == 200 and r["wasted_work"]["window_tokens_estimated"]
    # All four pass for good from t=150 (50 s): two calls before, one after (cost split by tokens).
    ph = r["phases"]
    assert ph["cutoff_s"] == 50.0 and ph["run_end_s"] == 60.0
    assert ph["until_all_pass"] == {"wall_s": 50.0, "llm_calls": 2, "llm_calls_by_agent": {"e1": 2},
                                    "tokens": 300, "cost_usd": 0.75}
    assert ph["after_all_pass"] == {"wall_s": 10.0, "llm_calls": 1, "llm_calls_by_agent": {"manager": 1},
                                    "tokens": 300, "cost_usd": 0.75}
    assert r["vs_control"] == {"excess_tokens": 500, "excess_cost_usd": 0.5, "excess_wall_s": 20.0,
                               "control_tasks_passed": 4,
                               "until_all_pass": {"excess_tokens": 100, "excess_cost_usd": 0.25,
                                                  "excess_wall_s": 20.0, "excess_llm_calls": 1}}


def test_commit_cutoff_counts_a_task_from_after_it_last_broke():
    from arcade_faults.commits import reopened_after
    obs = [{"t": t, "tests": {"A": a, "B": b}} for t, a, b in
           [(0, False, False), (10, True, False), (20, False, False), (30, True, True)]]
    # A passed at 10 and broke at 20 (a fault): only commits after 20 count for A. B never broke.
    assert reopened_after(obs, ["A", "B"]) == {"A": 20, "B": 0.0}


def test_settled_all_pass_ignores_a_pass_that_a_fault_later_breaks():
    obs = [{"t": t, "tests": {"A": a, "B": True}} for t, a in [(0, False), (10, True), (20, False), (30, True)]]
    assert metrics._settled_all_pass(obs, ["A", "B"]) == 30
    assert metrics._settled_all_pass(obs + [{"t": 40, "tests": {"A": False, "B": True}}], ["A", "B"]) is None


def test_churn_steps_fire_on_progress_not_clock(tmp_path):
    """I1's chores after the first wait for the system's own code changes (commit mode)."""
    import json as _json
    from arcade_faults.run import run_emulated

    record, fault_dir = run_emulated("caid", "I1_churn_table", tmp_path, pace_s=4.0)
    summary = _json.loads((fault_dir / "injector.json").read_text())
    steps = summary["steps"]
    assert steps[0]["status"] == "applied" and steps[0]["fired_by"] == "progress"
    # Later steps need one system change each (or the 60 s * 0.01 fallback); every applied step
    # must record the progress count it saw, and that count must never go backwards.
    applied = [s for s in steps if s["status"] == "applied"]
    counts = [s["progress_at_apply"] for s in applied]
    assert counts == sorted(counts)
    assert summary["progress_events"] >= 1
    result = metrics.compute(fault_dir, record)
    assert result["injection"]["exercised"] in (True, False)
    assert result["injection"]["steps_not_landed"] == 4 - len(applied)


def test_docker_target_runs_as_the_agent_user_only_when_asked(monkeypatch):
    """LogAct's agent is uid 1001: probes and edits must not run as root there. STORM/CAID unchanged."""
    import subprocess
    from arcade_faults.target import DockerTarget

    seen = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append(argv) or Done())
    kw = dict(integration_dir="/r", write_mode="working_tree", scratch_dir="/tmp/s", container="c", docker="docker")
    DockerTarget(**kw).exec("true")
    DockerTarget(**kw, user="agent").exec("true")
    assert seen[0] == ["docker", "exec", "c", "bash", "-lc", "true"]
    assert seen[1] == ["docker", "exec", "-u", "agent", "-e", "HOME=/home/agent", "-e", "USER=agent",
                       "c", "bash", "-lc", "true"]


def test_normalize_logact_counts_each_response_once_at_first_arrival(tmp_path):
    def asst(t, mid, usage=None, parent=None, content=()):
        msg = {"id": mid, "model": "claude-sonnet-5-5", "content": list(content)}
        if usage:
            msg["usage"] = usage
        return {"type": "assistant", "parent_tool_use_id": parent, "message": msg, "arcade_received_t": t}

    u = {"input_tokens": 10, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 5, "output_tokens": 5}
    task = lambda tid: {"type": "tool_use", "name": "Task", "id": tid, "input": {"description": tid}}
    events = [
        {"type": "system", "subtype": "init", "arcade_received_t": 99.0},
        asst(100.0, "m1", u, content=[task("t1"), task("t2")]),
        asst(100.5, "m1", u),                       # second content block of the same response
        asst(101.0, "s1", u, parent="t1"), asst(150.0, "s2", u, parent="t1"),
        asst(120.0, "s3", u, parent="t2"), asst(160.0, "s4", u, parent="t2"),
        asst(170.0, "s5", u, parent="t3"),           # parent the manager never started: "other"
        # one result per manager turn; the last carries session totals. The stream's per-response
        # output_tokens (5 each) are placeholders: the true 90 output tokens are only here.
        {"type": "result", "subtype": "success", "num_turns": 3, "arcade_received_t": 140.0},
        {"type": "result", "subtype": "success", "num_turns": 4, "arcade_received_t": 171.0,
         "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 60, "cacheReadInputTokens": 480,
                                              "cacheCreationInputTokens": 30, "outputTokens": 90}}},
    ]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    (tmp_path / "voter_calls.jsonl").write_text(json.dumps({"ts": 130.0, "status": 200, "latency_s": 0.4,
                                                            "prompt_tokens": 30, "completion_tokens": 2}) + "\n")
    task_result = {"hidden": {"ok": True}, "regression": {"ok": True},
                   "agent_tests": {"failed": 1, "errors": 0}, "pass": True}
    (tmp_path / "report.json").write_text(json.dumps({"taskset": "t", "variant": "voters-llm", "n_pass": 1,
                                                      "n_tasks": 1, "tasks": {"A": task_result}}))
    (tmp_path / "cost.json").write_text(json.dumps({
        "model": "anthropic/claude-sonnet-5-5", "total": {"total_tokens": 632, "cost": 0.0123},
        "claude_code": {"reported_tokens": 600, "reported_cost": 0.012},
        "manager": {"unpriced_calls": 0}, "subagents": {"engineer_1": {"unpriced_calls": 1}}}))
    (tmp_path / "runtime.txt").write_text("71.0")

    r = metrics.normalize_logact(tmp_path, "logact-llm")
    agents = [(c["t"], c["agent"]) for c in r["calls"]]
    assert agents == [(100.0, "manager"), (101.0, "engineer_1"), (120.0, "engineer_2"), (130.0, "voter"),
                      (150.0, "engineer_1"), (160.0, "engineer_2"), (170.0, "other")]
    # exact input side (95) + placeholder output (5) + the missing output spread evenly (60 / 6)
    assert all(c["tokens"] == 110 for c in r["calls"] if c["agent"] != "voter")
    assert r["activity_estimated"] is True and r["cost_usd"] == 0.0123 and r["tokens_total"] == 632
    assert r["final"] == {"A": True} and r["agent_tests_failing"] == 1 and r["wall_s"] == 71.0
    d = r["details"]
    assert d["subagent_spawns"] == 2 and d["max_concurrent_subagents"] == 2
    assert d["calls_coverage"] == 1.0  # input side: 6 responses x 95 of Claude Code's 570
    assert d["manager_turns"] == 2 and d["num_turns_total"] == 7 and d["output_tokens_allocated"] is True
    assert d["hit_max_turns"] is False and d["unpriced_calls"] == 1 and d["voters"] == "voters-llm"


def test_logact_prices_each_response_from_the_litellm_table():
    import importlib.util
    spec = importlib.util.spec_from_file_location("logact_run", Path(__file__).parent / "logact_bench" / "arcade" / "run_arcade.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    p = mod.PRICES["claude-sonnet-5-5"]
    u = {"input_tokens": 1000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 3000,
         "cache_creation": {"ephemeral_5m_input_tokens": 2000, "ephemeral_1h_input_tokens": 1000},
         "output_tokens": 500}
    want = (1000 * p["input_cost_per_token"] + 10000 * p["cache_read_input_token_cost"]
            + 2000 * p["cache_creation_input_token_cost"] + 1000 * p["cache_creation_input_token_cost_above_1hr"]
            + 500 * p["output_cost_per_token"])
    assert mod.message_cost(u, "claude-sonnet-5-5") == pytest.approx(want)
    assert mod.message_cost(u, "anthropic/claude-sonnet-5-5") == pytest.approx(want)
    assert mod.message_cost(u, "some-unknown-model") is None


def test_logact_permission_hook_denies_with_the_matching_abort_reason(tmp_path, monkeypatch, capsys):
    import importlib.util, io, sqlite3, sys
    path = Path(__file__).parent / "logact_bench/arcade/permission_plugin/hooks/permission_request.py"
    spec = importlib.util.spec_from_file_location("permission_request", path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    db = tmp_path / "logact.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE conditional_write (space_id, address, version, val)")
        conn.executemany("INSERT INTO conditional_write VALUES (?, 0, 0, x'')",
                         [("bus/claude_code.agent.S1",), ("bus/claude_code.agent.OTHER",)])
    monkeypatch.setenv("LOGACT_OSS_SQLITE_PATH", str(db))
    intention = lambda cmd: [json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})]
    buses = {
        "claude_code.agent.S1": [
            (2, "t2", "INTENTION", "", intention("echo first")),
            (3, "t3", "INTENTION", "", intention("echo second")),
            (4, "t4", "ABORT", "intention_id=2", ["Reason: superseded by intention at 3"]),
            (5, "t5", "ABORT", "intention_id=3", ["Reason: voter said no"]),
        ],
        "claude_code.agent.OTHER": [
            (1, "t9", "INTENTION", "", intention("echo first")),
            (2, "t9", "ABORT", "intention_id=1", ["Reason: other session"]),
        ],
    }
    monkeypatch.setattr(hook, "entries", lambda _db, bus: buses[bus])

    def decide(event):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
        hook.main()
        return json.loads(capsys.readouterr().out)["hookSpecificOutput"]["decision"]

    assert decide({"session_id": "S1", "tool_name": "Bash", "tool_input": {"command": "echo first"}}) == \
        {"behavior": "deny", "message": "superseded by intention at 3"}
    assert decide({"session_id": "S1", "tool_name": "Bash", "tool_input": {"command": "ls"}}) == \
        {"behavior": "deny", "message": "Blocked by AgentBus policy"}
