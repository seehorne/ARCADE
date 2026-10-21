# ARCADE benchmark harness

This harness runs coding agents on a repo with a known task dependency DAG, grades each task against a hidden test, and logs tokens, wall time, cost, and pass/fail to JSON. The checkpointing system and the baselines (isolated worktrees, shared directory) all plug into it, so they are measured the same way.

**TODOs:** single-agent runs work (step 3 of the plan). Multi-agent baselines and fault injection come next.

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

`exit_status` is usually `Submitted` (the agent finished), `LimitsExceeded` or `TimeExceeded` (it hit a cap), or an error name such as `AuthenticationError`. Failed runs are still graded and logged.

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
```


