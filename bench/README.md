# ARCADE benchmark harness

This harness runs coding agents on a repo with a known task dependency DAG, grades each task against a hidden test, and logs tokens, wall time, cost, and pass/fail to JSON. The checkpointing system and the baselines (isolated worktrees, shared directory) all plug into it, so they are measured the same way.

Single-agent runs, the two four-agent baselines, and the Part 2 agent
manager/controller are implemented. Fault injection and recovery policy come next.

The manager consumes Part 1 state-change events, derives DAG-aware wait/readiness
decisions, coordinates auditable task transfers, and emits the versioned snapshot
that Part 3 will use. See [MANAGER.md](MANAGER.md) for its contract and design.

The Part 1 tracker wraps each agent in parallel runs. It logs state changes
(codebase work, waits, non-codebase work, done) with per-file line counts, tokens,
and complexity metrics to `agents/<task>/states.jsonl`, and feeds them to the manager.
See [TRACKER.md](TRACKER.md).

Part 3 (versioned publish/pull, dependency-aware rollback, crash recovery) adds an `arcade`
mode next to the two baselines. See [RECOVERY.md](RECOVERY.md).

## Quick start

Requires Python 3.10+ and git. Run these from the repo root.

```bash
# 1. Create .venv, install deps, clone the TinyDB testbed at the pinned commit
bench/setup_testbed.sh            # ends with "228 passed"

# 2. Add an API key
cp bench/.env.example bench/.env  # then fill in ONE key (see below)

# 3. Run one agent on one task
cd bench
../.venv/bin/python -m arcade_bench.run_single --task A
```

A run prints one summary line, like this (numbers are illustrative):

```
[A] pass=True exit=Submitted steps=9 wall=74.2s tokens in/out=61234/3120 cost=$0.31
-> .../bench/runs/20261021-150209-single-A-1976d7/result.json
```

## The task set: `tinydb_diamond`

The testbed is [TinyDB](https://github.com/msiemens/tinydb). It is pure Python, and its 228 tests run in under a second. A slow environment would hide the effects we want to measure, so this testbed keeps any failures attributable to the agents.

There are four hand-written tasks in a diamond DAG:

```
        A  flatten()          tinydb/utils.py
       / \
      B   C                   B: Table.select()   C: Table.distinct()   (tinydb/table.py)
       \ /
        D  Table.summary()    uses select() and distinct()
```

- Every downstream hidden test imports code that only its upstream task adds. D's test fails if B is missing, even when A and C are present.
- B and C both add methods at the same place in `table.py`. Merging their changes produces a real textual conflict, which gives the conflict metric something to measure.
- The diamond covers all three failure modes in the motivation:
  - a fault in A **propagates** to B, C, and D;
  - redoing A **wastes** the work already done on B, C, and D;
  - D can sit **blocked** behind a slow B or C (priority inversion).

Each task directory holds three files:

| File | Purpose | Agent sees it? |
|---|---|---|
| `task.md` | The prompt | yes |
| `test_task.py` | The pass check, copied into `tests/` only at grading time | **no** |
| `oracle.patch` | Reference solution | no |

A task **passes** when its hidden test passes **and** the original 228-test suite still passes.

## What a run does

`run_single`:

1. Creates a fresh `git worktree` of the testbed under `bench/runs/<run_id>/workspace`.
2. With `--deps oracle` (the default), applies and commits the oracle patches of the task's dependencies. B is then measured on top of a correct A. Use `--deps none` to start from the bare base commit.
3. Runs **mini-swe-agent** with its stock tool-calling prompt (`mini.yaml`) and a bash-only action space. Commands run in the workspace, with `PYTHONPATH` pointing at that workspace's own copy of `tinydb`.
4. Saves the agent's diff, grades the result, writes `result.json`, and deletes the worktree. Add `--keep-workspace` to keep it for inspection.

### Output: `bench/runs/<run_id>/`

| File | Contents |
|---|---|
| `result.json` | `pass`, `exit_status`, `n_steps`, `agent_wall_time_s`, `tokens` (input/output/cache read/cache creation/total), `cost_usd`, test counts for hidden and regression tests, `files_changed`, and `steps[]` with per-step time, tokens, cost, and commands |
| `trajectory.json` | Full mini-swe-agent message history |
| `agent.patch` | The agent's changes relative to the workspace's starting commit |

Parallel runs also include `manager/events.jsonl`, `manager/decisions.jsonl`,
optional `manager/transfers.jsonl`, and `manager/snapshot.json`.

`exit_status` is usually `Submitted` (the agent finished), `LimitsExceeded` or `TimeExceeded` (it hit a cap), or an error name such as `AuthenticationError`. Failed runs are still graded and logged.

## Four-agent baselines

Both modes launch one mini-swe-agent per task (A, B, C, D) through a synchronized
start barrier. All four start at the pinned **bare base**, with no oracle dependency
patches. Each agent receives its task and the specifications of its transitive
prerequisites. It must ensure those prerequisites exist:

- **isolated:** four separate worktrees. Agents must implement missing prerequisites
  themselves; they cannot reuse another agent's edits.
- **shared:** all four agents execute in one worktree, without a write lock or DAG
  scheduler. They are told about the other agents and may reuse their edits.
  Their command executions and edits can race. Git metadata mutations are forbidden
  in the prompt, not enforced by a sandbox.

Run from `bench/`:

```bash
# Zero-cost fixtures: no API calls
../.venv/bin/python -m arcade_bench.run_parallel --mode isolated --scripted
../.venv/bin/python -m arcade_bench.run_parallel --mode shared --scripted

# Live trials: requires a configured API key
../.venv/bin/python -m arcade_bench.run_parallel --mode isolated
../.venv/bin/python -m arcade_bench.run_parallel --mode shared
```

The default model is the same as the single-agent runner. `--model`,
`--step-limit`, `--cost-limit`, and `--keep-workspace` are supported. Limits are
**per agent**: the default $3 cost limit allows approximately $12 per baseline,
or $24 for both (a final request can overshoot an agent's limit).

### Grading and integration

Hidden tests are injected only **after all four agents stop**. In isolated mode,
each agent is graded in its own worktree. Its complete patch is then applied to a
fresh integration worktree, in DAG order A, B, C, D. Non-applying patches are
recorded as rejected and left unapplied; later patches are still attempted.
There is no automatic conflict resolution, cherry-picking of selected hunks, or
integration agent. All four tasks are graded again in the resulting repository.
This intentionally simple integration policy can reject duplicate prerequisite
implementations as well as incompatible edits; rejection does not necessarily mean
the task's own code is incorrect.

In shared mode, every task is graded against the same final directory. Success
belongs to the final shared repository, not necessarily to the assigned agent.
Per-agent diffs are not attributed in shared mode because other agents can edit
during the same commands.

The scripted fixtures exercise the real agent loop, directory topology, concurrent
agent lifetimes, logging, and grading, not model capability. Isolated fixtures solve
each task plus its prerequisites independently: all four individual checks pass,
but three full patches are rejected as duplicate prerequisite edits at integration.
The shared fixture orders reference patch applications with bounded marker waits;
all four agent lifetimes overlap, but fixture writes are deliberately ordered.
It finishes with all four tasks passing and is **not** evidence of successful live
coordination or conflict-free concurrent writes.

### Measurements and artifacts

Each run saves `bench/runs/<run_id>/result.json`, `combined.patch`, and
`agents/<task>/result.json` plus `trajectory.json`. Isolated agents also have
`agents/<task>/agent.patch`. Worktrees are removed unless `--keep-workspace` is used.
Harness-level failures write `error.json` and raise rather than reporting success.

| Measurement | Definition |
|---|---|
| Per-agent tokens, cost, steps, wall time | Same accounting and instrumentation as the single-agent runner; elapsed time includes model and tool execution |
| `parallel_agent_wall_time_s` | Elapsed time across all four agent runs, excluding setup and grading |
| `total_wall_time_s` | Setup, agents, integration, and grading; excludes final artifact write and cleanup |
| Individual `pass`, `test`, `grading_scope` | Hidden and regression checks in each isolated directory, or the final shared directory |
| `tasks_passed`, `final_tests`, overall `pass` | Task checks in the final integrated/shared repository; overall pass requires all four |
| `integration.patch_rejection_count` | Whole patches rejected by `git apply --check` in isolated mode; not necessarily a textual merge conflict |
| `metrics.reported_conflict_command_count` | Commands whose captured output tail mentions conflict, patch rejection, Git index lock, or overwrite diagnostics; a heuristic, not verified conflicts |
| `commands[]` | Per-command timestamps, elapsed time, return code, output tail, and observed changed production Python files; submission has a null return code |
| `contention.overlapping_source_change_windows` | Pairs of overlapping commands from different shared agents that observed a change to the same `tinydb/**/*.py` file |
| `metrics.failed_command_step_tokens` | Tokens on steps with at least one nonzero command; each step counted once |
| `metrics.tokens_on_failed_task` | All tokens for an agent whose final task check fails; zero if it passes |

**Rework limitations:** overlapping change windows are contention exposure, not
proof that both commands wrote a file or overwrote each other. Snapshots can observe
another agent's edits and miss edits that are reverted before the next snapshot.
Failed commands can be useful testing, and failed-task work can still benefit
other tasks. Neither token proxy is exact wasted effort; `wasted_tokens` and
`confirmed_overwrite_count` are explicitly null rather than fabricated. These
baselines do not yet measure causal token waste, recovery, or fault propagation.
Source hashing adds tool-observation overhead in both modes. API/token accounting
retains the single-agent schema, including separately reported cache counters.

## Zero-cost sanity checks

Run these after changing anything in the harness or the tasks. No API key is needed.

```bash
cd bench
../.venv/bin/python validate_tasks.py   # every hidden test fails before its oracle patch, passes after
../.venv/bin/python -c "
from arcade_bench.run_single import run_single
from arcade_bench.scripted import oracle_model
from arcade_bench.tasks import TaskSet
ts = TaskSet.load()
r = run_single('B', model_name='scripted-oracle', model=oracle_model(ts.tasks['B'].dir / 'oracle.patch'))
print(r['pass'])"                        # True: a scripted agent applies the oracle through the real loop

# Parallel topology, overlapping agent lifetimes, integration failures, and metrics
../.venv/bin/python -m pytest -q test_parallel.py

# Part 2 state machine, DAG decisions, transfers, persistence, and runner integration
../.venv/bin/python -m pytest -q test_manager.py test_parallel.py
```

