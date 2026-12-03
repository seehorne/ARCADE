"""Git checkpoints and versioned exchange on real TinyDB worktrees."""

import subprocess

import pytest

from arcade_bench import TESTBED
from arcade_bench.recovery.checkpoint import GitCheckpointStore, delete_refs, git
from arcade_bench.recovery.exchange import GitExchange
from arcade_bench.recovery.log import EventLog
from arcade_bench.recovery.scripted import BAD_SEP, GOOD_SEP

pytestmark = pytest.mark.testbed


def apply(ts, task, wd, name="oracle.patch"):
    subprocess.run(["git", "apply", str(ts.tasks[task].dir / name)], cwd=wd, check=True)


def publish(ex, agent, wd):
    version, paths = ex.snapshot(agent, wd)
    return ex.log.record_publish(agent, version, paths)


def pull(ex, agent, producer, version, wd):
    changed, conflicts = ex.merge_version(agent, producer, version, wd)
    ex.log.record_pull(agent, version, producer)
    return changed, conflicts


def test_snapshot_restore_roundtrip_leaves_head_and_index_alone(tmp_path, ts, worktrees, namespace):
    wd = worktrees("a")
    store = GitCheckpointStore(tmp_path / "store", namespace=f"{namespace}/ckpt")
    utils = wd / "tinydb" / "utils.py"
    utils.write_text(utils.read_text() + "# v1\n")
    (wd / "notes.txt").write_text("kept")
    c1 = store.snapshot("A", wd, "c1")

    utils.write_text(utils.read_text() + "# v2\n")
    (wd / "notes.txt").unlink()
    (wd / "later.txt").write_text("discard me")
    store.restore(wd, c1)

    assert utils.read_text().endswith("# v1\n")
    assert (wd / "notes.txt").read_text() == "kept"
    assert not (wd / "later.txt").exists()
    assert git(wd, "rev-parse", "--short=7", "HEAD") == ts.base_commit
    assert subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=wd).returncode == 0  # index == HEAD
    assert delete_refs(TESTBED, namespace) == 1


def test_diamond_exchange_merges_shared_upstream_and_reports_the_b_c_conflict(tmp_path, ts, worktrees, namespace):
    wd = {a: worktrees(a) for a in "ABCD"}
    log = EventLog()
    ex = GitExchange(log, TESTBED, ts.base_commit, tmp_path / "ex", namespace=f"{namespace}/pub")
    apply(ts, "A", wd["A"])
    assert publish(ex, "A", wd["A"]).paths == ("tinydb/utils.py",)
    for c in "BC":
        assert pull(ex, c, "A", "A@v1", wd[c])[1] == ()
        apply(ts, c, wd[c])
        publish(ex, c, wd[c])

    assert pull(ex, "D", "C", "C@v1", wd["D"])[1] == ()  # A's flatten arrives via C ...
    _, conflicts = pull(ex, "D", "B", "B@v1", wd["D"])  # ... and again via B
    assert conflicts == ("tinydb/table.py",)
    assert "<<<<<<<" in (wd["D"] / "tinydb" / "table.py").read_text()
    assert git(wd["D"], "rev-parse", "--short=7", "HEAD") == ts.base_commit

    assert ex.upstream_closure("B@v1") == ["A@v1", "B@v1"]
    assert ex.dependencies_of("C@v1") == {"A": "A@v1"}
    final = worktrees("final")
    assert ex.materialize(["B@v1"], final) == ()
    assert ex.materialize(["B@v1", "C@v1"], final) == ("tinydb/table.py",)


def test_repull_merges_against_the_previously_pulled_version(tmp_path, ts, worktrees, namespace):
    """B already has A@v1 plus its own work; pulling A@v2 must apply only A's v1 -> v2 change."""
    a, b = worktrees("A"), worktrees("B")
    ex = GitExchange(EventLog(), TESTBED, ts.base_commit, tmp_path / "ex", namespace=f"{namespace}/pub")
    apply(ts, "A", a)
    publish(ex, "A", a)
    pull(ex, "B", "A", "A@v1", b)
    apply(ts, "B", b)
    utils = a / "tinydb" / "utils.py"
    utils.write_text(utils.read_text().replace(GOOD_SEP, BAD_SEP))
    publish(ex, "A", a)

    changed, conflicts = pull(ex, "B", "A", "A@v2", b)
    assert conflicts == () and changed == ("tinydb/utils.py",)
    assert BAD_SEP in (b / "tinydb" / "utils.py").read_text()
    assert "def select" in (b / "tinydb" / "table.py").read_text()  # B's own work survives


def test_integrate_refreshes_producers_whose_fix_never_reached_the_sink(tmp_path, ts, worktrees, namespace):
    a, b = worktrees("A"), worktrees("B")
    ex = GitExchange(EventLog(), TESTBED, ts.base_commit, tmp_path / "ex", namespace=f"{namespace}/pub")
    apply(ts, "A", a)
    publish(ex, "A", a)
    pull(ex, "B", "A", "A@v1", b)
    apply(ts, "B", b)
    publish(ex, "B", b)  # B@v1 contains A@v1
    utils = a / "tinydb" / "utils.py"
    utils.write_text(utils.read_text().replace("def flatten(", "# fixed later\ndef flatten("))
    publish(ex, "A", a)  # A@v2 never pulled by B
    final = worktrees("final")
    out = ex.integrate(["A", "B"], ["B"], final, latest={"A": "A@v2", "B": "B@v1"})
    assert out["versions"] == ["B@v1"] and out["conflicts"] == []
    assert out["refreshed"] == [{"agent": "A", "from": "A@v1", "to": "A@v2"}]
    assert "# fixed later" in (final / "tinydb" / "utils.py").read_text()
    assert "def select" in (final / "tinydb" / "table.py").read_text()
