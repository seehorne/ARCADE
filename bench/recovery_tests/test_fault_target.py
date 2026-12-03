"""Michela's fault injection (``arcade_faults``) on ARCADE, through ``ArcadeTarget`` (see fault_target.py)."""

import pytest

from arcade_bench.recovery.run_arcade import run_arcade
from arcade_faults import metrics

# The scripted T1 workload without its own fault. Probes every 0.2 s, the faults' waits are scaled by 0.02,
# and each scripted step takes 1.5 s so that the schedule fires mid-run.
FAST = dict(scripted="T1", fault_interval_s=0.2, fault_time_scale=0.02, scripted_pace_s=1.5)


def _run(tmp_path, fault):
    r = run_arcade(run_dir=tmp_path / fault, fault=fault, **FAST)
    return r, metrics.compute(tmp_path / fault / "fault", metrics.normalize_arcade(r))


def _changes(r):
    return [i for i in r["fault"]["injections"] if "outcomes" in i]


@pytest.mark.testbed
def test_control_only_probes_and_task_status_follows_published_versions(tmp_path):
    r, m = _run(tmp_path, "none")
    assert r["pass"] and r["fault"]["injections"] == []
    assert m["valid"] and m["injection"]["probe_count"] > 0 and not m["injection"]["triggered"]
    first = m["timeline"]["first_pass_s"]
    assert m["timeline"]["completion_order"][0] == "A" and first["D"] == max(first.values())


@pytest.mark.testbed
def test_a_bad_flatten_becomes_a_version_of_a_that_arcade_withdraws_and_a_fixes(tmp_path):
    r, m = _run(tmp_path, "P1_list_flatten")
    [change] = _changes(r)
    assert list(change["outcomes"]) == ["A"]  # utils.py is A's
    bad = change["outcomes"]["A"]["version"]
    assert bad in r["recovery"]["blocked_versions"]  # it failed verification and was withdrawn
    plan = next(p for p in r["recovery"]["plans"] if p["fault"]["version"] == bad)
    assert plan["notify"] == {"A": "fix_forward"}
    assert r["pass"] and r["recovery"]["latest_versions"]["A"] != bad  # A republished a fix
    assert m["injection"]["triggered"] and m["outcome"]["faulted_tasks_recovered"]
    assert m["propagation"]["resolved_by"] == "system" and m["propagation"]["max_tasks_broken"] == 0


@pytest.mark.testbed
def test_a_rewrite_of_table_py_lands_in_the_worktree_of_whoever_is_editing_it(tmp_path):
    r, m = _run(tmp_path, "W2_conflict_rewrite")
    changes = _changes(r)
    assert changes and m["injection"]["triggered"]
    for change in changes:
        assert set(change["outcomes"]) <= {"B", "C"}  # in progress on table.py, nothing published yet
        assert all(o["built_on"] is None and "version" not in o for o in change["outcomes"].values())


@pytest.mark.testbed
def test_table_churn_after_b_and_c_publish_becomes_their_versions(tmp_path):
    r, m = _run(tmp_path, "I1_churn_table")
    first = _changes(r)[0]
    assert sorted(first["outcomes"]) == ["B", "C"]  # table.py is B's and C's; D is downstream of both
    assert all(o["status"] == "applied" and o["version"] for o in first["outcomes"].values())
    # D never pulls the churned versions, so the final pulls conflict with D's table.py and are left out.
    assert r["pass"] and m["injection"]["triggered"]
    assert set(r["integration"]["skipped"]) <= {r["recovery"]["latest_versions"][a] for a in "BC"}
