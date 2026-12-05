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
