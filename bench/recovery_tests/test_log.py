from arcade_bench.recovery.events import Checkpoint, Pull
from arcade_bench.recovery.planner import plan_semantic
from recovery_tests.helpers import History


def test_seq_is_strictly_increasing():
    h = History("AB")
    h.pub("A")
    h.pull("B", "A@v1")
    seqs = [e.seq for e in h.log.events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


def test_apply_plan_retracts_only_after_restore_point():
    h = History("AB")
    h.pub("A")
    pre = h.ck("B", "pre-pull")
    pull = h.pull("B", "A@v1")
    h.pub("B")
    h.ck("B", "post-publish")
    plan = plan_semantic("A@v1", h.log.active())
    retracted = h.log.apply_plan(plan)["B"]
    assert pull in retracted
    assert all(e.seq > pre.seq for e in retracted)
    assert pre in h.log.checkpoints("B")  # the restore point itself stays active
    assert not any(isinstance(e, Pull) for e in h.log.active() if e.agent == "B")
    assert h.log.blocked == {"A@v1", "B@v1"}


def test_second_fault_uses_new_timeline_not_retracted_one():
    h = History("ABCD")
    h.pub("A")  # A@v1
    h.ck("D", "pre-pull")
    h.pull("D", "A@v1")
    h.pub("A")  # A@v2 faulty
    h.ck("B", "pre-pull")
    h.pull("B", "A@v2")
    h.pub("B")  # B@v1
    h.ck("D", "pre-pull")
    h.pull("D", "B@v1")
    h.ck("D", "pre-pull")
    h.pull("D", "C@v0")  # (C@v0 never published; harmless)
    h.log.apply_plan(plan_semantic("A@v2", h.log.active()))

    # Recovery continues: A republishes, B and D redo their pulls, and C publishes for the first time.
    h.pub("A")  # A@v3
    h.pull("B", "A@v3")
    h.pub("B")  # B@v2
    h.pub("C")  # C@v1
    h.pull("D", "B@v2")
    new_pre = h.ck("D", "pre-pull")
    h.pull("D", "C@v1")

    plan2 = plan_semantic("C@v1", h.log.active())
    assert plan2.affected == {"D"}
    assert plan2.targets["D"] == new_pre
    assert isinstance(plan2.targets["D"], Checkpoint)


def test_latest_unblocked_version_skips_blocked():
    h = History("A")
    h.pub("A")
    h.pub("A")
    h.log.blocked.add("A@v2")
    assert h.log.latest_unblocked_version("A").version == "A@v1"


def test_to_json_roundtrip_shape():
    h = History("AB")
    h.pub("A")
    h.pull("B", "A@v1")
    h.log.apply_plan(plan_semantic("A@v1", h.log.active()))
    data = h.log.to_json()
    assert {e["type"] for e in data["events"]} == {"Checkpoint", "Publish", "Pull"}
    assert any(e["retracted"] for e in data["events"])
    assert data["plans"][0]["targets"]["B"]["checkpoint"] == "B-ck1"
