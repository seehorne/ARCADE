# Part 3: Recovery (the `arcade` mode)

**Owner:** Ruiqi. **Branch:** `part-3-ruiqi`, built on top of `part-1`.
**Status:** works end to end on TinyDB with scripted agents, at zero cost, including Michela's fault injection.
Not yet run with a real LLM.

This page is for teammates who have not looked at Part 3 yet. The first half covers what Part 3 does, what is
finished, and how to try it in a few minutes. The second half is reference material.

- [In short](#in-short)
- [How Part 3 fits with Parts 1 and 2](#how-part-3-fits-with-parts-1-and-2)
- [Terms used on this page](#terms-used-on-this-page)
- [Example: scenario T1, step by step](#example-scenario-t1-step-by-step)
- [What is done](#what-is-done) and [what is not done yet](#not-done-yet)
- [Try it](#try-it)
- [Results](#results)
- Reference: [code map](#code-map), [changes to shared files](#changes-to-files-owned-by-others),
  [scenarios and faults](#scenarios-and-fault-injection), [strategies](#strategies),
  [Michela's faults on ARCADE](#michelas-fault-injection-on-arcade), [harness integration](#how-it-plugs-into-the-harness),
  [checkpoint scheduling](#prioritizing-expensive-progress-checkpoint-scheduling),
  [handing off a task](#handing-off-a-task-with-its-checkpoint),
  [durability](#durability-resuming-after-the-process-dies), [recovery model](#recovery-model-in-brief)
- [Questions for the team](#questions-for-the-team) and [known limitations](#known-limitations)

## In short

The two baselines in `run_parallel` show the gap that Part 3 fills:
- **isolated:** every agent works in its own worktree and cannot see the others' code. Each agent re-implements
  its prerequisites, and the final merge breaks: only 1 of 4 tasks pass, even with no fault.
- **shared:** all agents edit one directory. Integration works (4/4), but nothing can be undone. One bad change
  in an upstream task leaves 0/4.

Part 3 adds a third mode, `arcade`. It keeps the isolation and adds two things.

1. **Versioned code exchange.** Agents still work in separate worktrees, and share code through two commands:
   - `arcade-publish` turns the agent's current work into a new version (`A@v1`, `A@v2`, ...);
   - `arcade-pull A` merges the version of A selected by the manager into the caller's worktree.

   The manager records each published version, its verification, and every pull.
2. **Dependency-aware recovery.**
   - **Bad code** (a *semantic fault*). When a published version turns out to be wrong, only the agents that built
     on it are rolled back, each to the step just before it pulled the bad version. The author fixes the bug, and
     everyone else keeps their work.
   - **Crashes.** A crashed agent resumes from its latest checkpoint, and nobody else is disturbed. If the whole
     Python process dies, `--resume` continues the run from disk.
   - **Handoffs.** An agent that keeps crashing hands its task, with its latest checkpoint, to a new agent, which
     continues where it stopped ([details](#handing-off-a-task-with-its-checkpoint)).
   - **Checkpoint scheduling.** Under a checkpoint budget, agents whose unsaved work is the most expensive to
     redo are saved first ([details](#prioritizing-expensive-progress-checkpoint-scheduling)).

On TinyDB, `arcade` gets the final product right in all six scenarios. Every comparison strategy loses to it in at
least one scenario, either by leaving wrong work behind or by redoing more work. In one scenario a simpler strategy
is cheaper than `arcade`; see [Results](#results).

## How Part 3 fits with Parts 1 and 2

```text
  agents A, B, C, D (mini-swe-agent), one git worktree each
     |                      |                                  |
     | before every step    | arcade-publish / arcade-pull     | state changes, metrics
     v                      v                                  v
  Part 3 controller ---> Part 3 exchange                  Part 1 tracker
  (checkpoints,           (Git refs and                       |
   verification,           three-way merges)                   v
   recovery plans)                                       Part 2 manager
     ^                                                         |
     +------- snapshot.json (task DAG, versions, pulls) -------+
```

- The tracker feeds agent state events and metrics to the manager.
- The planner computes the rollback plan. The manager records the plan and owns the sharing blocks,
  hold decisions, and releases. The recovery controller carries out restores and sends publication,
  verification, and pull updates to the manager. It keeps a
  corresponding record in the recovery timeline for the planner, with the same sequence numbers as the
  manager's publication and pull records. Git refs and merging stay in Part 3. See [MANAGER.md](MANAGER.md).

## Terms used on this page

| Term | Meaning |
|---|---|
| Version | One agent's work at the moment it ran `arcade-publish`: `A@v1`, `A@v2`, ... |
| Pull | `arcade-pull A` merges A's latest good version into the caller's worktree, with a git three-way merge. |
| Checkpoint | A git commit of an agent's worktree, plus its position in the conversation. One is taken before every step and right after every publish. Restoring a checkpoint rewinds both the files and the conversation. |
| Semantic fault | Published code is wrong. Verification finds it. |
| Crash | An agent's model call or process fails. Its code is not known to be wrong. |
| Verification | Each new version is graded together with every version upstream of it. Today the grader is the hidden tests. The earliest failing version is blamed. |
| Tainted | A bad version, and every version built on top of it. |
| Rollback | Restore an agent to its checkpoint just before it first pulled a tainted version. Its work after that point is discarded. |
| Fix forward | The author of the bad version is not rolled back. It is told that its version failed verification, and publishes a fix. |
| Hold | A rolled-back agent waits for a verified replacement, or for the runtime to report exhaustion or timeout. |
| Park | Submission marks the task done and keeps its thread available for recovery until the run settles. |
| Handoff | An agent that cannot continue gives its task to a new agent through the manager's transfer. The new agent continues from the old one's checkpoint: its files and its conversation. |
| Strategy | The rule that decides who rolls back. `arcade` is ours; the others are [comparison strategies](#strategies). |

## Example: scenario T1, step by step

The task set is the TinyDB diamond from [README.md](README.md). A implements `flatten`. B (`select`) and C
(`distinct`) build on A. D (`summary`) builds on B and C. All four agents are scripted, but they run real commands
on real TinyDB code. The steps below come from the event log of an actual run.

1. A implements `flatten` and publishes **A@v1**. C pulls A@v1.
2. A tidies its code and publishes **A@v2**. Just before this publish, the fault injector breaks `flatten`: nested
   keys lose their separator, so `address.city` becomes `addresscity`.
3. B pulls A@v2 and implements `select` on top of it. It writes a snapshot test of its own output, which now
   encodes the broken keys, and publishes **B@v1**.
4. Meanwhile, D has pulled C@v1 and asks for B. Its pull waits, because B@v1 has not been verified yet.
5. Verification of B@v1 fails. Checking the upstream versions shows that A@v2 already fails A's own tests, so A@v2
   is blamed.
6. The `arcade` strategy plans the recovery:
   - A@v2 and B@v1 are withdrawn, and nobody can pull them any more.
   - B is rolled back to its checkpoint just before it pulled A@v2. Its 5 steps since then are discarded.
   - A gets a fix-forward notice, repairs `flatten`, and publishes **A@v3**.
   - B is held until A@v3 passes verification. It then redoes its work on A@v3 and publishes **B@v2**.
   - C never saw A@v2 and D never saw B@v1, so neither is touched.
7. D's waiting pull returns B@v2. D finishes, and the final integrated product passes all four hidden tests.

The run takes 36 model steps instead of 27 (+9). For comparison, restarting everyone costs +22, and rolling everyone
back to before the bad publish costs +16. Fixing A without rolling B back (`forward_only`, +4) is cheaper, but B@v1,
built on the bad code, never reaches the product: D's pull of B gets nothing, B never publishes again, and the final
integration cannot merge B@v1 into D's version. The graded product passes only because D's scripted merge writes
B's method itself; B's own work, including its snapshot test, is missing.

## What is done

| Piece | What it does | Code (`arcade_bench/recovery/`) | Tests (`recovery_tests/`) |
|---|---|---|---|
| Event log and planner | Records publishes, pulls, checkpoints and faults. Decides who rolls back and to where, who fixes forward, who waits, and in what order. | `events.py`, `log.py`, `planner.py` | `test_planner.py`, `test_planner_properties.py` (against a brute-force oracle), `test_log.py` |
| Checkpoints | Snapshot a worktree into git without touching its HEAD or index, and restore it. Refs are scoped to the run and cleaned up afterwards. | `checkpoint.py` | `test_checkpoint_exchange.py` |
| Code exchange | Git version refs, pulls as three-way merges with real conflict markers, and final integration | `exchange.py`, `environment.py` | `test_checkpoint_exchange.py`, `test_environment.py` |
| Runtime controller | Runs before every agent step: takes the checkpoint, applies rollbacks and notices, holds, parks, handles crashes | `controller.py` | `test_controller.py` |
| Verification | Grades each new version with its upstream, in the background. Pulls can wait for the verdict. | `verify.py` | `test_controller.py` |
| `arcade` mode | Runs the four TinyDB tasks like `run_parallel`, with the same output layout and the Part 1 tracker | `run_arcade.py`, `tracking.py` | `test_run_arcade.py`, `test_tracking.py` |
| Comparison strategies | Five strategies for bad code and three for crashes, all on the same harness | `baselines.py`, `compare_recovery.py` | `test_baselines.py`, `test_scenarios.py` |
| Fault injection | One-shot bad-code and crash injection in all three modes (arcade, isolated, shared) | `faults.py` | `test_faults.py` |
| Michela's faults on ARCADE | A `Target` that maps her six faults onto the exchange: probes see the merged visible versions, and edits become versions of the file's owners | `fault_target.py`, `controller.py` | `test_fault_target.py` |
| Checkpoint scheduling | Under a budget, saves the agents with the most expensive unsaved work first ("prioritizing expensive progress"). Policies are compared in simulation and in real runs. | `ckpt_schedule.py`, `ckpt_sim.py`, `ckpt_harness.py`, `controller.py` | `test_ckpt_schedule.py` |
| Task handoff | An agent whose crash restarts are used up hands its task and checkpoint to a new agent, through Part 2's two-phase transfer and Part 1's `release()` | `controller.py`, `run_arcade.py` | `test_handoff.py` |
| Scenarios | Six scripted TinyDB scenarios, zero cost | `scripted.py` | `test_scenarios.py`, `test_handoff.py` |
| Resume after the process dies | Durable state on disk, then `--resume RUN_DIR` | `controller.py`, `run_arcade.py` | `test_resume.py` |
| Part 2 snapshot reader | Failed tasks, DAG descendants, and a recovery order ranked by Part 1's cost metrics | `snapshot_adapter.py` | `test_snapshot_adapter.py` |

All 102 Part 3 tests pass. The 43 other bench tests (`test_tracker.py`, `test_manager.py`, `test_parallel.py`,
`test_faults.py`) also still pass.

## Not done yet

- **Live LLM run.** The arcade prompt is written (`run_arcade.arcade_prompt`), but it has not been tried with a
  real model. This needs an API key and an agreed model and budget.
- **Finer taint.** Rollback is decided per version. In T3 this rolls back agents whose own work did not depend on
  the bug. Tracking which files or functions a consumer actually used would fix that.
- **Checkpoint scheduling with real agents.** The policies are compared in simulation and in scripted runs, with
  assumed tokens and step lengths. A live run would check those profiles.
- **Repeated runs.** Each result below is a single run. For strategies that roll agents back mid-task, thread
  timing can shift step counts by one or two.
- **Open questions** for Ellie, Marilyn and Michela, listed [below](#questions-for-the-team).

## Try it

Run these from `bench/`, after `setup_testbed.sh`. Everything here is scripted, so it costs nothing and needs no API
key.

```bash
# One scenario (about 10 s)
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1
# [arcade/T1/arcade] pass=True tasks=4/4 faults=1 rollbacks={'A': 0, 'B': 1, 'C': 0, 'D': 0} ...

# The same kind of fault caught later, under a comparison strategy that gets it wrong
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T2 --strategy no_cascade

# Kill the whole process mid-run (exit code 137), then resume it
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1 --run-dir /tmp/r1 --kill B:6
../.venv/bin/python -m arcade_bench.recovery.run_arcade --resume /tmp/r1

# The full comparison: every scenario x strategy, plus the baselines with the same fault (about 7 min)
../.venv/bin/python -m arcade_bench.recovery.compare_recovery     # writes results/recovery_comparison.md

# B's model stops working for good: its task goes to a new agent, B-w2, from B's latest checkpoint.
# With --no-handoff, B exits instead and its remaining work is lost.
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T6
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T6 --no-handoff

# Checkpoint scheduling: a run under a budget, then one that also crashes B at its third step
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T5 --checkpoint-policy priority --checkpoint-budget 0.02
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T5 --no-inject --crash B:3 --checkpoint-policy priority
# The policy comparison: simulated (about 15 s), then in real runs (about 25 min)
../.venv/bin/python -m arcade_bench.recovery.ckpt_sim             # writes results/checkpoint_priority.md
../.venv/bin/python -m arcade_bench.recovery.ckpt_harness         # writes results/checkpoint_harness.md

# Tests (102, about 12 min). Add test_tracker.py test_manager.py test_parallel.py test_faults.py for the whole bench.
../.venv/bin/python -m pytest -q recovery_tests

# Live run with the same model and limits as the baselines (needs an API key; not tried yet)
../.venv/bin/python -m arcade_bench.recovery.run_arcade
```

Each run writes `bench/runs/<run_id>/` in the same layout as `run_parallel`:
- `result.json`, `agents/*/` (including Part 1's `states.jsonl`; after a handoff, the new agent's log is
  `states.<agent>.jsonl`, such as `agents/B/states.B-w2.jsonl`), `manager/` and `combined.patch`;
- `recovery/events.json`: the publish, pull, checkpoint and fault log, with withdrawn events marked;
- `recovery/summary.json`: per-agent rollbacks, discarded steps and tokens, crashes, wait times, and every plan;
- `recovery/state.json`: the controller's durable state, used by `--resume`;
- `faults/`: what was injected, and when;
- `run_config.json`: the run's settings.

The harness metric `wasted_tokens`, which is `None` in the baselines, is filled with the tokens of discarded steps.

## Results

All runs below are scripted on real TinyDB code with injected faults, and cost nothing. There is one run per cell.
The full tables, including discarded steps, clean agents' extra work, and missed or unnecessary rollbacks, are in
[results/recovery_comparison.md](results/recovery_comparison.md).

Each cell gives two things:
- whether the work is right: **ok** means the final product passes grading (the four hidden tests plus the original
  suite), every agent's latest version is in it, and no snapshot test an agent wrote is left failing. A strategy
  that skips a needed rollback still passes grading, because the producer's fix reaches the product at the final
  integration. What stays wrong is the consumer's own work, built on the broken upstream code:
  - its snapshot test is left failing in the product, counted as **stale tests** (Michela's `grade()` reports them
    under `agent_tests` and leaves them out of the grade); or
  - its version is **left out** of the product, because the final integration cannot merge it;
- the extra model steps over a fault-free run, which takes 27 steps for T1 to T3, 26 for T4 and T5, and 30 for T6.

| Strategy | T1 caught early | T2 caught late | T3 harmless bug | T4 crash before publish | T5 crash after publish | T6 handoff |
|---|---|---|---|---|---|---|
| **arcade** | ok, +9 | ok, +15 | ok, +15 | ok, +1 | ok, +1 | ok, +3 |
| no_cascade | ok, +9 | **1 stale test** (D's), +9 | ok, +9 | | | |
| time_cut | ok, +16 | ok, +21 | ok, +21 | | | |
| restart_all | ok, +22 | ok, +27 | ok, +27 | ok, +10 | ok, +18 | ok, +70 |
| forward_only | **B's work left out**, +4 | **2 stale tests** (B's and D's), +4 | ok, **+4** | | | |
| restart_agent | | | | ok, +3 | ok, +18 | ok, +25 |

The same fault, injected into A's `flatten` in the two baselines:

| Baseline | No fault | `drop_separator` (T1) | `drop_empty_mappings` (T3) |
|---|---|---|---|
| isolated | 1/4 | 0/4 | 0/4 |
| shared | 4/4 | 0/4 | 3/4 |

**Where ARCADE wins, by baseline:**
- **isolated:** the final integration fails even without a fault (1/4), because every agent re-implements its
  prerequisites. ARCADE shares versions and integrates 4/4.
- **shared:** it has no recovery, so one bad `flatten` leaves 0/4. ARCADE recovers to 4/4.
- **no_cascade:** leaves wrong work when a fault is caught late (T2). D's own snapshot test stays wrong, because D is
  never rolled back.
- **forward_only:** leaves wrong work whenever a consumer's own work was built on the bug. In T1, B's version never
  reaches the product (see the [example](#example-scenario-t1-step-by-step)). In T2, B's and D's snapshot tests are
  left failing. It is cheap (+4) because it redoes nothing.
- **time_cut:** always correct, but redoes clean work. In T1 it costs +16 instead of +9, and C redoes 5 steps it did
  not need to.
- **restart_all:** correct, but the most expensive. In T6 it restarts everyone at each of B's three crashes (+70).
- **restart_agent:** when an agent crashes after publishing (T5), restarting its task withdraws its version, so
  everyone who built on it restarts too (+18). ARCADE resumes from the checkpoint after the publish (+1). The same
  holds when the task is handed off (T6): the new agent starts B's task over and D redoes its work (+25), while
  ARCADE's new agent continues from B's latest checkpoint (+3).
- **No handoff:** an agent whose model stops working exits, and the rest of its task is never done. In T6, B@v2
  is never made (`--no-handoff`).

**Where ARCADE loses (T3):** if the bug does not affect anything the consumers built, rolling them back is wasted
work. forward_only (+4) and no_cascade (+9) beat ARCADE (+15) there. This is the price of deciding taint per
version; see [Not done yet](#not-done-yet).

---

# Reference

## Code map

The pure core has no harness dependencies and is the easiest place to start reading. The rest wires it into the
harness.

| File | Role |
|---|---|
| `events.py`, `log.py` | The event record (publish, pull, checkpoint, fault) and the log, with withdrawal of a discarded timeline |
| `planner.py` | Rollback planning for bad code and for crashes (pure functions) |
| `baselines.py` | The comparison strategies, as planners with the same interface |
| `checkpoint.py` | Git-backed worktree checkpoints with run-scoped refs |
| `exchange.py` | Versions, pulls (three-way merge), final integration |
| `environment.py` | Intercepts the `arcade-publish` and `arcade-pull <TASK>` commands |
| `controller.py` | The runtime: step hooks, recovery, waiting pulls, holds, parking, crashes, handoffs, durable state |
| `verify.py` | Hidden-test verification of each version, with upstream blame |
| `tracking.py` | Connects recovery to the Part 1 tracker |
| `snapshot_adapter.py` | Reads the Part 2 manager snapshot |
| `run_arcade.py` | The `arcade` mode entry point (`--scripted`, `--strategy`, `--crash`, `--kill`, `--resume`, `--no-handoff`); builds the agents that take over handed-off tasks |
| `faults.py` | One-shot fault and crash injection for all three modes |
| `fault_target.py` | The `Target` for Michela's `arcade_faults` (see [below](#michelas-fault-injection-on-arcade)) |
| `ckpt_schedule.py`, `ckpt_sim.py`, `ckpt_harness.py` | Checkpoint scheduling under a budget, its simulation, and its comparison in real runs (see [below](#prioritizing-expensive-progress-checkpoint-scheduling)) |
| `scripted.py` | The scripted agents, the six scenarios, and workload W for checkpoint scheduling |
| `compare_recovery.py` | Runs every scenario under every strategy, plus the baselines, and writes `results/` |

## Changes to files owned by others

- `run_parallel.py` (Ellie): an optional `agent_hooks` argument, 4 lines. It is used to inject the same fault into
  the baselines. With the default `None`, behaviour is unchanged.
- `README.md` (repo root) and `bench/README.md`: a short pointer to this page.
- `arcade_faults/run.py` (Michela): `--system arcade` now runs ARCADE itself through `ArcadeTarget`. The old
  shared-directory path is kept as `--system shared`. `--dry-run` with `arcade` runs the scripted agents.
  `bench/README.md`'s "Where faults land" table says the same.
- `requirements.txt`: one line, `hypothesis`, for the planner's property tests.

- `tracker.py` (Marilyn), for [handoffs](#handing-off-a-task-with-its-checkpoint): a new `AgentTracker.release()`
  ends the agent's open state with an `end` event marked `"released"`, without finishing the task, so that the
  manager accepts the transfer. The end-of-state details it shares with state changes moved into a helper,
  `_end_details()`, unchanged. Nothing else calls `release()`.
- `manager.py` (Ellie), for handoffs: `complete_transfer` now also moves recovery holds that name the old agent,
  either as the agent waiting or as a producer it waits on, to the new agent (6 lines). Without this, a consumer
  held on B would still wait on the agent B after B-w2 took B's task over, and releasing that hold raised an error.

## Scenarios and fault injection

All scenarios run four scripted agents on the real TinyDB diamond (`recovery/scripted.py`).

**Faults are injected, not scripted** (`recovery/faults.py`):
- A fault fires once and is remembered on disk. A replay after a rollback, or a resumed process, therefore produces
  correct code, which is fair to every strategy.
- The same injector works in all three modes. In arcade mode it fires right before A's n-th publish. In
  `run_parallel` it fires at a step boundary once `flatten` exists, through the new `agent_hooks` argument.
- A mutation edits `flatten` directly when it recognises the code. Otherwise it wraps `flatten` with the same wrong
  behaviour, so it also works on code a real model wrote.

| Fault | Effect | Who notices |
|---|---|---|
| `drop_separator` | nested keys joined without `sep` (`addresscity`) | the hidden tests of A, B, C and D, and every snapshot test written meanwhile |
| `drop_empty_mappings` | empty nested mappings dropped instead of kept | only A's own hidden test |

**Contamination is real work going wrong.** Every consumer writes a snapshot test of its own feature
(`tests/test_golden_<X>.py`), computed with whatever upstream code it has at that moment. This is a common agent
habit. If the upstream code was wrong, the consumer's own test encodes the wrong behaviour. Once the upstream is
fixed, that test fails, unless the consumer is rolled back and redoes it. "Needs rollback" in the table below is
this ground truth.

**Conflict rule.** On a `utils.py` conflict, D keeps the side it just pulled. It rebuilds `table.py` from B's and
C's specs. Every strategy gets the same rule.

| Scenario | What happens | Needs rollback | Clean |
|---|---|---|---|
| T1 | A@v2 drops the separator; only B pulled it; caught when B publishes | B | C |
| T2 | the same fault, caught late, when D publishes, after B and D built on it | B, D | C |
| T3 | A@v2 drops empty mappings; no consumer's work depends on that | nobody | B, C, D |
| T4 | B crashes before it publishes | B | A, C, D |
| T5 | A crashes after B and C built on its published version | A | B, C, D |
| T6 | B's model fails for good after D built on B@v1; B's task is handed off | B | A, C, D |

T6 gives B more work after its first version: it waits until D has pulled B@v1, then documents `select` in its
test and publishes **B@v2**. From its sixth step on, every call to B's model fails (an outage, not a bug), so B's
crash restarts cannot help.

## Michela's fault injection on ARCADE

Michela's `arcade_faults` lands the same six faults (`P1`, `P2`, `W1`, `W2`, `I1`, `I2`; see [README.md](README.md#fault-injection))
on every system through a `Target`. A Target answers three questions: where the integration point is, how to
probe it, and how to edit code there. ARCADE has no shared directory, so `recovery/fault_target.py` maps each
question onto the exchange. The injector itself is unchanged.

| The injector needs | `ArcadeTarget` gives it |
|---|---|
| An integration point to probe | `workspaces/fault-integration/`, a worktree rewritten before each probe with the merge of every agent's latest *visible* version: not withdrawn and, under `gate`, already verified. A version that does not merge cleanly with the ones before it is left out. Before D publishes, B's and C's `table.py` conflict; resolving that is D's task. |
| Task status | Each task's hidden test, run on its own agent's latest visible version. Each verdict is cached per version. |
| Activity triggers (for example, lines added to `table.py`) | Every agent's worktree as well, so a trigger can fire on unpublished work |
| An edit | A change to the agents that own the file (below) |

**Who an edit lands on.** The owners are the most upstream agents whose latest version or worktree changed the
file. `utils.py` is A's. `table.py` is B's and C's, and D is downstream of both. If nobody has touched the file
yet, the owners are the DAG's sources (A). For each owner:
- the file is taken from its latest version, or from the base commit, and the edit is applied;
- the change is merged into the owner's worktree, and the agent gets an `outside_change` notice at its next step;
- if the owner has published, the change also becomes its next version (for example, `A@v3`). That version is
  verified and pulled like any other.

So an injected fault is handled like a bad publish. P1 breaks `flatten`, so it becomes a version of A that fails
verification. ARCADE withdraws it, and A fixes forward. The churn faults (I1, I2) become new versions that
consumers pull.

```bash
# One fault, with the scripted T1 agents (about 40 s)
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1 --fault P1_list_flatten \
    --fault-interval 0.2 --fault-time-scale 0.02 --pace 1.5

# Every fault through Michela's runner, with her metrics
../.venv/bin/python -m arcade_faults.run run --system arcade --fault all --dry-run
```

With `--fault`, the scenario's own fault is turned off, and every publish is verified. The run records each edit,
and the versions it made, in `result.json` under `fault.injections`. The injector's files are in `fault/`. A fault
run cannot be resumed with `--resume`.

**Dry-run results** (one seed). ARCADE runs the scripted T1 agents. The shared baseline is Michela's emulation,
which lands oracle patches on a timer:

| Fault | ARCADE: tasks | ARCADE: how it ended | Shared baseline: tasks |
|---|---|---|---|
| none (control) | 4/4 | | 4/4 |
| P1 `flatten` expands lists | 4/4 | withdrawn by verification; never visible at the integration point (0 tasks broken) | 1/4 |
| P2 `flatten` ignores `sep` | 4/4 | same | 3/4 |
| W1 P1, then restored | 4/4 | same, before the injector's restore | 4/4 (the injector restored it) |
| W2 conflicting rewrite | 4/4 | landed in B's and C's unpublished work, which they then published | 2/4 |
| I1 churn in `table.py` | 4/4 | hard task D finished 3.9 s later than the control | 3/4 |
| I2 churn in `utils.py` | 4/4 | D finished 2.3 s later | 4/4 |

Before drawing conclusions from this table, note:
- ARCADE's verifier is the hidden tests, an oracle (see [Questions](#questions-for-the-team), item 6).
- The scripted A repairs `flatten` when told its version failed. A live model would have to work out the fix.
- The emulated shared baseline has no agents that react to the fault.
- Final integration leaves out a producer's latest version if it conflicts with the sink's version, and lists it
  under `integration.skipped`. In I1 this drops the last chore edits to `table.py` from the product, which shows
  up as `lost_lines`. Grades are unaffected, and none of the T1–T5 runs in [Results](#results) has such a conflict.

## Prioritizing expensive progress: checkpoint scheduling

The proposal's rule: when several agents want a checkpoint, rank them by the time and tokens spent since their last
checkpoint, the cost of saving their current state, and how long they have waited. Checkpoints required before
sharing or receiving code go first.

By default Part 3 checkpoints every step, which costs about 0.07 s per snapshot on TinyDB, so nobody ever has to
wait. `--checkpoint-policy` puts step checkpoints under a budget instead (`recovery/ckpt_schedule.py`). That
matters when snapshots are slow (a large repository, a container) or there are many agents.

- **Budget.** Snapshot seconds per wall-clock second, for all agents together. `--checkpoint-budget 0.05` means at
  most 5% of the run. Every checkpoint is charged its measured time.
- **Required checkpoints** are never scheduled: an agent's first, `pre-pull` and `post-publish`. They are always
  taken, and charged too. Because `post-publish` is always there, a crash still never cascades to consumers.
- **Requests.** At each step boundary, an agent with unsaved work asks for a checkpoint. Unsaved work is the tokens
  Part 1's tracker has counted since the agent's last checkpoint or restore, plus its working seconds.
- **Rank** (`priority`): `(tokens + 100 x seconds) x step length / snapshot cost x (1 + waited / 30 s)`.
  - Step length: an agent with long steps waits longer for its next chance, so putting it off costs more.
  - Snapshot cost: a moving average of the agent's measured snapshot times.
  - Waiting: the longer a request waits, the higher it ranks, so none starves.
- **Grant.** A request is granted when the budget covers its cost plus the costs of every waiting request that
  ranks above it. Budget is held back for higher-ranked agents that are still in the middle of a step.
- **Policies to compare** against `priority`: `fifo` (oldest request first, which amounts to taking turns) and
  `most_unsaved` (unsaved work only, without snapshot cost, step length or waiting). Unbudgeted: `every_step` (the
  default) and `interval:<k>`.

```bash
# A crash scenario under a 2% budget
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T5 --checkpoint-policy priority --checkpoint-budget 0.02

# The policy comparison (about 15 s): writes results/checkpoint_priority.md
../.venv/bin/python -m arcade_bench.recovery.ckpt_sim
```

**How it was evaluated.** A scripted TinyDB scenario lasts about 15 s, which is too short for a budget to matter.
The comparison therefore runs the same `CheckpointScheduler` in a discrete-event simulation (`recovery/ckpt_sim.py`),
and then in real runs of a longer workload ([below](#in-real-runs)). The simulation covers an hour of agents with
different step lengths, tokens per step, snapshot costs and sharing rates, and gives every policy the same sequence
of steps. The metric is the **expected loss**: the tokens an agent loses if it
crashes at a random moment.

| Fleet (four agents) | Budget | fifo | most_unsaved | **priority** |
|---|---|---|---|---|
| diamond: D is a hard task with long, token-heavy steps | 3% | 8,002 | 6,457 | **6,536** |
| | 5% | 4,232 | 3,656 | **3,654** |
| big_workspace: B works cheaply, but its snapshots take 0.8 s | 3% | 22,515 | 11,549 | **12,397** |
| | 5% | 10,685 | 5,368 | **6,372** |
| uniform: four identical agents | 5% | 1,507 | 1,538 | **1,563** |

On 200 random four-agent fleets, compared with `fifo`, `priority` loses less work in 103, 149 and 173 fleets (at
3%, 5% and 8%) and more in 13, 10 and 11. The median reduction is 1%, 11% and 19%, and the best tenth of fleets
lose 24%, 38% and 51% less. Full tables are in [results/checkpoint_priority.md](results/checkpoint_priority.md).

What this shows:
- **Ranking beats taking turns.** When agents differ, saving the ones with the most unsaved work first cuts the
  expected loss by 14–45% in the fleets above. With identical agents there is nothing to rank, and the policies
  tie, within 4%.
- **The extra terms are not yet shown to pay off.** Against `most_unsaved`, which ranks by unsaved work alone,
  `priority` is about even. On random fleets at 5% it loses less in 84 and more in 66, and its worst case is
  higher more often, because it lets an agent with a costly snapshot build up more unsaved work. The waiting term
  does bound that build-up compared with the same rule without it (`test_ckpt_schedule.py`).

### In real runs

`recovery/ckpt_harness.py` runs the same comparison in the harness: real git checkpoints, the real controller and
scheduler, and Part 1's tracker counting tokens. The workload is W, the T4/T5 workflow without a fault, with every
working step followed by a few more (`scripted.WORKLOADS`). The scripted agents report unequal tokens and pause
unequally per step, like the simulation's `diamond` fleet with time scaled down tenfold:

| Agent | A | B | C | D |
|---|---|---|---|---|
| Tokens per step | 1,500 | 4,000 | 4,000 | 30,000 |
| Seconds per step | 0.3 | 0.5 | 0.5 | 1.0 |

A run takes about 50 s, under a 5% budget. Expected loss is measured as in the simulation: the controller
integrates each agent's unsaved tokens over its working time.

| Policy | Expected loss (mean of 3 runs) | The 3 runs | D's expected loss | Worst unsaved | Snapshot time |
|---|---|---|---|---|---|
| every_step (no budget) | 724 | | 1,888 | 30,000 | 19.0% |
| fifo | 13,617 | 13,068 / 13,727 / 14,056 | 27,013 | 150,000 | 6.8% |
| most_unsaved | 16,097 | 24,297 / 12,365 / 11,628 | 18,639 | 150,000 | 6.8% |
| **priority** | **12,803** | 12,352 / 13,103 / 12,956 | **16,817** | **120,000** | 6.8% |

- **priority beats fifo in every round**, by 6% on average. The gain comes from D, the agent whose work is
  dearest: its expected loss drops by 38%, while B and C lose more (about 10,000 to 13,500 each). The gain is
  smaller than in simulation (14% on `diamond` at 5%) because, in a run this short, required checkpoints take most
  of the budget: snapshots took 6.8% of the time, above the 5% budget.
- **most_unsaved is unstable.** In one run, B got no scheduled checkpoint at all and C got one, and the expected
  loss nearly doubled. priority's waiting term prevents this, and its worst unsaved work is the lowest.
- **every_step** keeps the loss near zero, but spends 19% of the run on snapshots.

The same workload with one in-process crash per run (`--crash AGENT:STEP`) gives the tokens a restore actually
discards:

| Crash at | fifo | most_unsaved | priority |
|---|---|---|---|
| B's step 10 | 12,000 | 12,000 | 16,000 |
| B's step 20 | 16,000 | 20,000 | 16,000 |
| B's step 30 | 16,000 | 32,000 | 32,000 |
| D's step 8 | 90,000 | 90,000 | 90,000 |
| D's step 16 | 60,000 | 30,000 | 60,000 |
| D's step 24 | 60,000 | 30,000 | 30,000 |
| total | 254,000 | 214,000 | 244,000 |

Each restore discards exactly the whole steps left unsaved (here 1 to 8 steps). A crash at one fixed step shows
only what the schedule happened to leave unsaved at that moment, so these single runs vary with timing. The
expected loss above averages over every moment and is the steadier measure. Full tables:
[results/checkpoint_harness.md](results/checkpoint_harness.md).

`test_ckpt_schedule.py` also runs T5 under `priority` and `fifo` with a 2% budget, and checks that:
- there are fewer step checkpoints than with `every_step`, and more unsaved work;
- every required checkpoint is still taken;
- A's crash restores only A, to a point after its publish;
- `--crash` crashes only the agent named, and a run killed mid-way resumes.

Beyond the unit tests, every scenario was run under each budgeted policy with a 2% budget, once to the end and once
killed at B's third step and resumed, and workload W was run with D crashed at its eighth step under each policy
(33 runs). In every run the policy was applied, each agent took its first checkpoint and one after every publish,
Part 1's logs matched the manager's journal, and W's crash restored only D.

## Handing off a task with its checkpoint

An agent may crash for good: its model keeps failing, or its process cannot be restarted. Restarting it, as for any
crash, only works so many times (`max_crash_restarts`, 2). After that, the task goes to a new agent, which
continues from the old agent's checkpoint, so the work up to that point is kept. This uses all three parts:

1. **Part 3** sees the third crash. It registers a new agent (`B-w2` for task B) with the manager and asks for a
   transfer (**Part 2**, `request_transfer`). If the manager refuses, the old agent exits, as it would without
   handoffs.
2. The strategy's crash planner picks the checkpoint to hand over, as for any crash. `arcade` picks the latest one,
   which is never before the agent's last publish, so nothing cascades. `restart_agent` picks the first one, so the
   new agent starts over and B's versions are withdrawn.
3. Part 3 builds the new agent and ends the old agent's open state (**Part 1**, `AgentTracker.release()`). It then
   completes the transfer. The handoff record gives the checkpoint, its git tree, the workspace, the files changed
   since the base commit, the length of the restored conversation, and why the old agent stopped.
4. The new agent takes over the task's worktree, conversation, step log and spending so far. Before its first
   step, the same restore as for a crash puts the checkpoint's files and conversation in place, and the agent is
   told that it is taking over the task. Its tracker starts with `"trigger": "handoff"`.
5. If anything fails after step 1, the transfer is cancelled and the old agent exits.

**Slots and agents.** The recovery runtime keeps one slot per task: its worktree, checkpoints, conversation and
versions. The event log stays keyed by task, so versions are still `B@v1`, `B@v2` and a pull of B still means task
B, whoever works on it. Calls to the manager, which keys agents and tasks separately, name the agent currently
working on the slot. Recovery holds move with the task when it is transferred (the small change to `manager.py`
above).

**Limits.** A task is handed off at most once (`max_handoffs`). If the new agent's model fails too, as in an outage
of the model itself, it gets its own crash restarts and then exits, instead of handing the task on forever. The new
agent uses the run's model; scripted runs give it the task's script without the outage.

**Resume.** `recovery/state.json` records which agent works on each slot, and the controller saves it right after
the manager completes the transfer. That save is the handoff's commit point. After a kill, `--resume` rebuilds the
agent that state.json names, and replays the completed transfer into the fresh manager just before the new agent's
first event, so the manager's journal and the trackers agree again. If the process died before the save, the
transfer is not replayed: the old agent is restored as after any crash, and hands the task off again.

**In T6** (the [results](#results) above, with the extra steps over the 30 steps of a fault-free run):

| Strategy | Final product | Extra steps | Steps discarded | Who redid work |
|---|---|---|---|---|
| **arcade** | ok, B@v2 made by B-w2 | +3 | 0 | nobody |
| restart_agent | ok | +25 | 22 | B-w2 (from the start), D |
| restart_all | ok | +70 | 67 | everyone, at each crash |
| `--no-handoff` | B exits; **B@v2 is never made** | | | |

Without a handoff the graded product still passes, because the hidden tests only cover what B@v1 already does.
What is lost is the rest of B's task.

`test_handoff.py` checks the tracker's release, the transfer, and the holds directly. In the harness it checks T6
under `arcade` and `restart_agent`, without handoffs, with the transfer refused or failing at completion, and with
the new agent's model failing too. It also kills the process after the handoff, and at three points during it
(after the old agent's release, after the manager completes the transfer, and after the controller saves it), and
checks that each resumed run finishes B's task with one transfer and that Part 1's logs match the manager's
journal. Beyond the unit tests, T6 was killed at every second step of every agent under `arcade` (17 points, some
after the handoff), at two points under each other strategy and under each checkpoint policy, and resumed. Every
run handed B's task off exactly once, to `B-w2`, with the checkpoint its strategy calls for, and Part 1's logs
matched the manager's journal.

## Strategies

The strategies (`recovery/baselines.py`) are simulated approximations of how each kind of system recovers. They
share the same harness, checkpoints and exchange, so only the recovery decision differs.

| Strategy | Bad code (semantic fault) | Crash |
|---|---|---|
| `arcade` | roll back every agent that transitively built on the bad version; the author fixes forward | latest checkpoint, which is never before the last publish, so nothing cascades. A handoff passes on the same checkpoint. |
| `no_cascade` | roll back only the direct consumers | as arcade |
| `time_cut` | per-agent checkpoint/restart with no dependency graph: everyone goes back to before the bad publish | as arcade |
| `restart_all` | everyone restarts from the start of their task | everyone restarts |
| `forward_only` / `restart_agent` | no rollback; the author fixes forward (a CAID/STORM-style "fix task") | the crashed task restarts from scratch, and its consumers cascade. A handoff passes on the first checkpoint. |

## How it plugs into the harness

| Integration point | What Part 3 does there |
|---|---|
| `InstrumentedAgent.step_hooks` | Before every step, in the agent's thread:<br>• apply pending recovery, rollbacks before notices;<br>• wait while held behind an upstream fix;<br>• take a step-boundary checkpoint;<br>• save the conversation, then the controller state.<br>Every publish also gets a checkpoint right after it. |
| The agent's `env` | `ExchangeEnvironment` wraps `RecordingEnvironment` and handles `arcade-publish` and `arcade-pull <TASK>` in-process. Every other command passes through unchanged. Intercepted commands appear in `env.commands` with `"arcade": true`. |
| `agent.run` | `controller.run_agent` replaces it.<br>• After submitting, the thread **parks** instead of exiting, because a later fault can reopen a finished task.<br>• An exception is treated as a crash and recovered by the strategy's crash planner, at most twice per agent.<br>• At the third crash, the task is [handed off](#handing-off-a-task-with-its-checkpoint) to a new agent. |
| Verification | `HiddenTestVerifier` grades the upstream closure of scheduled publications with `tasks.grade`. It reports each result to the controller and stops at the earliest failure. In `gate` mode, pulls wait for scheduled checks. `optimistic` mode allows early pulls. Scenarios with selective checks can also share unchecked versions. |
| Part 1 tracker → Part 2 manager | `tracking.TrackerBridge` reports pulls and holds as waits, submission as `done`, and a recovery restart as an explicit reopen. It absorbs files written by pulls and restores so they are counted as external changes. |
| Manager snapshot | `ManagerView` reads schema v1 or v2. Version 2 also exposes publication verification and individual pulls. The coarse recovery comparison uses failed tasks, DAG descendants, and Part 1's cost and token metrics. |
| Final product | The controller selects each task's latest non-withdrawn candidate. `GitExchange.integrate` merges the sink candidates first, then refreshes producers. The harness grades the resulting tree. A producer version that conflicts with the sink's version is left out and listed under `integration.skipped`. |

## Durability: resuming after the process dies

Every agent step atomically saves its conversation, `steps.json` and `commands.json`. Then the controller atomically
rewrites `recovery/state.json` with the event log, Git version refs, manager sharing records and recovery
decisions, pending directives, and verifier results. An agent
that is rolled back and then held saves both before it starts waiting, because the other agents keep rewriting
`state.json` while it waits, and that file must never be ahead of the conversation.
`--resume RUN_DIR` rebuilds the run from these files:

- **Agents.** An agent that had submitted, with nothing pending, parks again. An agent with a recovery already
  scheduled gets that recovery. Every other agent goes through the normal crash path, back to its latest checkpoint,
  so a withdrawn publish would still cascade correctly.
- **Manager.** The old journal moves to `manager.pre-crash-N/` and is replayed into a fresh manager. States that
  were open are closed as `interrupted`. Recovery decisions are then restored with their original timestamps,
  along with active holds and sharing blocks.
- **Trackers.** They continue the same `states.jsonl`, with their counters carried over. A tracker hands each event
  to the manager before it writes the event to its own log, so a kill between the two leaves the log one event
  short. The resume first appends whatever the manager journal has and the log lacks, including the `interrupted`
  closures, marked `"restored_from": "manager_journal"`. The two then agree again.
- **Verifications** that were in flight are queued again.
- **Torn lines.** A kill in the middle of appending to `events.jsonl` or `states.jsonl` can leave a half-written
  last line. The resume drops it (and cuts it from `states.jsonl`, which keeps growing).

`test_resume.py` kills a run with `os._exit` in the middle of a recovery, then resumes it. It checks that the run
passes, that A still fixes forward, that no event is rejected, and that every agent's `states.jsonl` matches the
manager journal again, with no state left open. A second kill lands while B is held after its rollback, and checks
that B's discarded steps are counted once.

Beyond the unit tests, the whole process was killed at every second step of every agent in T1–T6 (112 points) and
resumed. Every run passed, matched the logs above, rolled back only the agent that was restored, never withdrew a
version, and each agent discarded at most one more step than without the kill.

## Recovery model in brief

- **Checkpoint.** A git commit of the worktree, built from a private index and kept alive by a run-scoped ref
  (`refs/arcade/<run_id>/...`). HEAD and the index are not touched. With the commit, a checkpoint records
  `msg_index`: mini-swe-agent's message list only grows, so restoring the conversation means truncating it there.
  A rollback rewinds the conversation, but not `n_calls` or `cost`.
- **Pull.** `git merge-tree` three-way merges the producer's latest unblocked version into the consumer's worktree.
  The merge base is the consumer's previous pull of that producer, or the base commit if there is none. Real
  conflicts are left as markers and reported to the agent.
- **Planner** (`planner.py`, pure functions).
  - It finds the latest point in each agent's history that does not depend on a tainted version, and repeats this
    until nothing changes (a rollback can taint further versions).
  - It holds agents until the producers they depend on republish.
  - It orders recovery upstream first, then by the amount of work at stake.
  - Property tests check it against a brute-force oracle.

## Questions for the team

1. *Ellie:* is the `agent_hooks` argument on `run_parallel` acceptable, or would you rather expose another hook
   point?
2. **Recovery after submission.** The manager and tracker now record completion and reopening as separate
   events. The runtime keeps submitted agents parked while the run can still discover faults.
3. **Part 1 tracker** (*Marilyn*).
   - **Absorbing foreign changes.** A named `WorkspaceObserver.absorb()` would replace the bridge's
     `observer.end(observer.begin())`. Without either, pulled code is credited to the consumer's next command:
     `test_tracking.py` shows a read-only `cat` counted as +19 lines.
   - **Complexity delta.** It compares touched files with the base commit, so for a file an agent both pulled into
     and edited, it includes the pulled code.
   - **Arcade commands.** `arcade-publish` and `arcade-pull` are not counted in `commands`.
4. **Fault injection** (*Michela*).
   - Your `arcade_faults` now runs on ARCADE through `ArcadeTarget`. Part 3 keeps `recovery/faults.py` for T1–T5,
     because comparing recovery strategies needs the fault at an exact point (right before A's second publish),
     plus crashes. Is it fine to keep both?
   - In ARCADE, a consumer gets a producer's newer version only when it pulls again. It is not told when a
     producer publishes a version that is not a fix, such as I1's chore edits to `table.py`. Should consumers be
     notified, or pull automatically? Either one would change the T1–T5 numbers: in T1, for example, C would pick
     up A@v2.
5. **Priority metrics** (*Michela, Marilyn*). The recovery order ranks the work at stake by Part 1's `cost_usd`, then
   `tokens_total` (and `estimated_lost_cost`, if anyone reports it). Should complexity or DAG position weigh in?
6. **Verification policy.**
   - Today the verifier is the hidden tests, which is an oracle. A real deployment would verify with the agents' own
     tests, or with tests written by a reviewer agent.
   - `gate` or `optimistic`: which should the evaluation use?
7. **Checkpoint frequency and priority.** By default there is one before every step, at about 70 ms each against
   model steps of several seconds. Under a budget, [checkpoint scheduling](#prioritizing-expensive-progress-checkpoint-scheduling)
   decides who goes first. The snapshot-cost and waiting terms come from the proposal. In simulation they are about
   even with ranking by unsaved work alone; in real runs, ranking by unsaved work alone starved an agent once, and
   the waiting term prevents that. Should we keep both terms, or simplify?
8. **Handoffs** (*Ellie, Marilyn*).
   - *Ellie:* recovery holds are keyed by agent, so `complete_transfer` now moves them to the new agent. Would you
     rather key holds by task?
   - *Marilyn:* is `AgentTracker.release()` the right way for a tracker to end its state without finishing?
   - Today the task always goes to a new agent, and only after repeated crashes. Should an agent that has finished
     its own task take it over instead? Should the manager also trigger a handoff, for example for an agent that
     has stopped making progress?

## Known limitations

- **No live run yet.** See [Not done yet](#not-done-yet).
- **Taint is per version.** A consumer that pulled a bad version is rolled back even when its own work does not
  depend on the bug (T3).
- **One run per cell.** The scripts are deterministic, but thread timing can shift step counts by one or two for
  strategies that roll agents back mid-task.
- **Resume caveats.**
  - Part 1 line counts from the state interval that was open when the process died are lost.
- **Checkpoint scheduling** is evaluated in simulation and in scripted runs, with assumed agent profiles. In runs
  as short as the scripted ones, required checkpoints alone can exceed the budget. Checkpoints are only taken at
  step boundaries, so a request waits at least until the agent's current step ends.
- **Michela's faults on ARCADE** have only been run dry, with the scripted T1 agents and the oracle verifier.
  A fault run cannot be resumed after the process dies.
- **Handoffs** go only to a new agent, at most once per task, and only after repeated crashes. The new agent uses
  the run's model.
- **Paths must not contain `:`.** The harness puts the workspace on `PYTHONPATH`, and a colon splits it.
- **Hold timeout.** A producer that gives up or exceeds `wait_timeout_s` can release a consumer to do other
  work. Sharing stays blocked pending a verified replacement.
