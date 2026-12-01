# Part 3: Recovery, and the `arcade` mode

Part 3 adds the piece that the isolated and shared baselines lack: **versioned code exchange** between isolated
worktrees, together with **dependency-aware recovery** built on top of it.

Agents share code only through `arcade-publish` and `arcade-pull <TASK>`. Every publish, pull and checkpoint is logged.

When a published version turns out to be wrong, the planner works out which agents actually built on it. Only
those agents are rolled back, each to the step just before its pull of the bad version. The faulty producer fixes
forward, and everyone else keeps their work.

An agent that throws an exception (an API error or a harness bug) is restored to its latest checkpoint and continues.

Everything lives in `bench/arcade_bench/recovery/` and `bench/recovery_tests/`. The branch sits on top of
`part-1`, so the arcade mode uses Marilyn's Part 1 tracker exactly as `run_parallel` does. Existing files change in
only two places: one line in `requirements.txt` (`hypothesis`, for the planner's property tests) and a pointer in
`README.md`. `tracker.py`, `manager.py` and `run_parallel.py` are untouched.

## Quick start

Run these from `bench/`, after `bench/setup_testbed.sh`.

```bash
# Zero-cost scripted scenario on TinyDB (no API calls, about 10 s)
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1
# [arcade/T1] pass=True tasks=4/4 faults=1 rollbacks={'A': 0, 'B': 1, 'C': 0, 'D': 0} ...

# Live run with the same model and limits as the baselines (needs an API key; not tried yet)
../.venv/bin/python -m arcade_bench.recovery.run_arcade

# Tests (45, about 30 s; add test_tracker.py test_manager.py test_parallel.py for the whole bench)
../.venv/bin/python -m pytest -q recovery_tests
```

Each run writes `bench/runs/<run_id>/` in the same layout as `run_parallel`:
- `result.json`, `agents/*/` (including Part 1's `states.jsonl`), `manager/` and `combined.patch`;
- **`recovery/events.json`**: the full publish, pull, checkpoint and fault log, with retracted events marked;
- **`recovery/summary.json`**: per-agent rollbacks, discarded steps and tokens, crashes, checkpoints and wait times,
  plus every recovery plan.

The harness metric `wasted_tokens`, which is `None` in the baselines, is filled with the tokens of discarded steps.
The run's worktrees and refs are removed at the end unless you pass `--keep-workspace`.

## Scenario T1: what recovery buys

T1 is a scripted fault on the diamond. It uses real TinyDB code and a real merge conflict:

1. A publishes a correct `flatten` as A@v1, and C pulls A@v1.
2. A then "refactors" the key join and drops the separator, `f'{prefix}{k}'`. It publishes A@v2 without running
   its tests.
3. B pulls A@v2, builds `select` on top of it, and publishes B@v1.
4. Verifying B@v1 fails (2 hidden tests). The blame walk re-checks B's upstream, finds that A@v2 fails A's own
   hidden test, and blames **A@v2**.
5. The resulting plan:
   - **B** is rolled back to the step just before it pulled A@v2 (3 steps discarded) and held until A republishes.
   - **A** is told to fix forward. It had already submitted, so its task is reopened, and it publishes A@v3.
   - **C** is untouched, because it only ever pulled A@v1.
6. D pulls C@v1, then B@v2. It gets the real `table.py` conflict between B and C, resolves it, and publishes D@v1.
7. The final integrated workspace, which is D@v1, passes all four hidden tests and the 228-test regression suite.

Measured on one run (M4 Max):

| Agent | Steps | Rollbacks | Discarded steps | Notices |
|---|---|---|---|---|
| A | 11 | 0 | 0 | fix_forward |
| B | 8 | 1 | 3 | rollback |
| C | 5 | 0 | 0 | none |
| D | 6 | 0 | 0 | none (1 merge conflict resolved) |

Each checkpoint is a git snapshot of the worktree. There are 30 per run, taking 87 ms each (median), and a restore
takes about 60 ms.

From the manager snapshot alone, Part 3 could only redo by task: a fault in A means redoing A, B, C and D.
`snapshot_adapter.task_level_rollback` computes that coarse set, so the two can be compared on the same run.

What Part 1 records for T1:
- The manager accepts all 50 events, and every task ends `completed`.
- Each agent is credited only with its own edits. Only A is credited with `utils.py`; B, C and D are credited with
  `table.py` only.
- Code that arrived by pull or restore is reported separately, under `recovery.external_changes`. For example, D
  pulled in 69 lines.
- B's own `lines_added` (46) counts both of its `select` attempts, because the discarded one was real work.
- Blocked pulls, B's hold behind A, and parked agents appear as `waiting_agent` intervals in `states.jsonl`.

## How it plugs into the harness

| Integration point | What Part 3 does there |
|---|---|
| `InstrumentedAgent.step_hooks` | Before every step, in the agent's thread:<br>• apply pending recovery (restore files, truncate the conversation, append an `ARCADE recovery:` notice);<br>• wait while held behind an upstream fix;<br>• take a step-boundary checkpoint. |
| The agent's `env` | `ExchangeEnvironment` wraps `RecordingEnvironment` and handles `arcade-publish` and `arcade-pull <TASK>` in-process. Every other command passes through unchanged. Intercepted commands are added to `env.commands` in the same format, so `command_metrics` covers them. |
| `agent.run` | `controller.run_agent` replaces it. After submitting, the thread **parks** instead of exiting, because a later fault can reopen a finished task. The run ends once every agent is parked with nothing pending. An exception is treated as a crash and recovered, at most twice per agent. |
| Part 1 tracker → Part 2 manager | The tracker stays the manager's only source of state events, as in `run_parallel`. `tracking.TrackerBridge` adds what only Part 3 knows, through the tracker's public interface:<br>• a blocked pull, a hold, or a parked agent becomes `tracker.waiting_on_agent(...)`;<br>• `tracker.finish()` is called only when the run is quiescent, because recovery may reopen a submitted task;<br>• files written by a pull or a restore are absorbed in an observer window of their own (`observer.begin()` / `observer.end()`), so they are not credited to the agent's next command. |
| Manager snapshot | `ManagerView` reads `snapshot.json` (schema v1). It provides failed tasks (a fault signal), DAG descendants, a recovery order, and the task-level baseline. |
| Grading | `HiddenTestVerifier` grades every publish with `tasks.grade` in a throwaway worktree at the version's commit, before any consumer can see it. On failure it blames the earliest failing upstream version. |

### Recovery model in brief

- **Checkpoint.** A git commit of the worktree, built from a private index and kept alive by a run-scoped ref
  (`refs/arcade/<run_id>/…`). HEAD, the index and the agent's files are not touched. Together with the commit, a
  checkpoint records `msg_index`; mini-swe-agent's message list is append-only, so restoring the conversation means
  truncating it there.
- **Pull.** `git merge-tree` three-way merges the producer's latest unblocked version into the consumer's worktree.
  The merge base is the consumer's previous pull of that producer, or the base commit if there is none. Changes that
  both sides already have merge cleanly. Real conflicts are left as markers and reported.
- **Planner** (`planner.py`, pure).
  - It computes the greatest consistent cut over the event log and cascades over tainted versions until nothing
    changes.
  - The producer either fixes forward (the default) or is rolled back.
  - Agents are held until the producers they depend on republish.
  - Recovery runs upstream first, and otherwise larger lost work first.
  - It is tested against a brute-force oracle with property tests.
- **Crash.** The agent is restored to its latest checkpoint. Checkpoints are taken at every step boundary, which
  includes the step right after a publish, so a crash never cascades.

## Questions for the team

1. **Who owns publish and pull?** For now it lives in `recovery/exchange.py`.
   - *Ellie:* should the manager record publish and pull events, or should it read Part 3's `events.json`? Either
     way, this dependency record is what makes recovery version-level instead of task-level.
2. **`done` is terminal in both the manager and the tracker.** I worked around this without touching either file: a
   parked agent is reported as `waiting_agent`, and as `done` only at the end. The alternative is a "reopen task"
   operation in both.
3. **Part 1 tracker** (*Marilyn*).
   - **Absorbing foreign changes.** The bridge calls `observer.end(observer.begin())` right after a pull or a
     restore. That works, but a named `WorkspaceObserver.absorb()` would make the intent explicit and survive
     refactors.
     - Without it, pulled code is credited to the consumer's next command. `test_tracking.py` shows this: one
       read-only `cat` after a pull is counted as +19 lines.
   - **Complexity delta.** `code_complexity_delta` compares touched files with the base commit. For a file that an
     agent both pulled into and edited, the delta includes the pulled code's complexity. In T1, D's delta of 18
     includes B's and C's methods.
   - **Arcade commands.** `arcade-publish` and `arcade-pull` are handled before the tracked environment, so they are
     not in Part 1's `commands` count. They are in the harness command list with `"arcade": true`.
4. **Fault injection.**
   - *Marilyn:* T1 uses a scripted bug. A fault injector can plug in through `step_hooks`, which is how the crash
     test injects one, or through the verifier.
   - A TinyDB-appropriate set of faults still needs to be chosen. Dropping the separator in `flatten` is one.
5. **Priority metrics** (*Michela, Marilyn*). `ManagerView.recovery_order` now ranks "work at stake" by Part 1's
   cumulative metrics, in this order: `estimated_lost_cost` if reported, then `cost_usd`, then `tokens_total`, and
   finally time spent working on the codebase. Is cost the right proxy, or should complexity or DAG position (e.g.
   `dag_downstream_tasks`) weigh in?
6. **Verification policy.** Publishes are verified before they are released. This holds the controller lock for
   about 1 to 3 s per grade, so other agents' exchange operations and step boundaries wait meanwhile. `--verify B,C,D`
   chooses which agents are checked. Alternatives are asynchronous verification, or verifying only at submit time.
7. **Checkpoint frequency.** The default is every step, which costs about 90 ms against model steps of seconds.
   `checkpoint_every=N` reduces it; pulls then take their own pre-pull checkpoint.

## Known limitations

- **Live mode has not been run.** The prompt (`run_arcade.arcade_prompt`) is written, but there is no API key on
  this machine yet.
- **A crash is an exception inside the agent's thread**, not the death of a process. Resuming in a fresh process from
  `trajectory.json` was prototyped separately and is not wired in here.
- **Edge case with `checkpoint_every > 1`.** If one assistant message runs a file-changing command and then a pull,
  the pre-pull checkpoint holds those file changes but not that message.
- **Discarded steps count against limits.** A rollback rewinds the conversation but not `n_calls` or `cost`, so
  discarded steps use up the agent's step and cost limits. This also keeps Part 1's `model_calls` metric monotonic.
- **Hold timeout.** A held agent is released when its producer gives up (parks without republishing) or after
  `wait_timeout_s`.
- **Final integration** merges the latest unblocked version of each sink task. On the diamond, that is D's version.
