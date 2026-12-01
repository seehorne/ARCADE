# Part 3: Recovery, and the `arcade` mode

Part 3 adds the piece that the isolated and shared baselines lack: **versioned code exchange** between isolated
worktrees, and **dependency-aware recovery** built on top of it.

- **Exchange.** Agents share code only through `arcade-publish` and `arcade-pull <TASK>`. Every publish, pull and
  checkpoint is logged.
- **Semantic faults.** When a published version turns out to be wrong, the planner works out which agents actually
  built on it. Only those agents are rolled back, each to the step just before it pulled the bad version. The
  faulty producer fixes forward, and everyone else keeps their work.
- **Crashes.** A crashed agent resumes from its latest checkpoint. That checkpoint is never earlier than its last
  publish, so other agents are never affected. If the whole process dies, the run resumes from disk.

Everything lives in `bench/arcade_bench/recovery/`, `bench/recovery_tests/` and `bench/results/`. The branch sits
on top of `part-1`, so the arcade mode uses Marilyn's Part 1 tracker exactly as `run_parallel` does.

Changes to existing files:
- `requirements.txt`: one line (`hypothesis`, for the planner's property tests).
- `README.md`: a pointer to this file.
- `run_parallel.py`: an optional `agent_hooks` argument (4 lines), used to inject the same fault into the baselines.
  With the default `None`, its behaviour is unchanged.

`tracker.py` and `manager.py` are untouched.

## Quick start

Run these from `bench/`, after `bench/setup_testbed.sh`. Everything marked *scripted* costs nothing and needs no API
key.

```bash
# One scripted scenario (about 10 s)
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1
# [arcade/T1/arcade] pass=True tasks=4/4 faults=1 rollbacks={'A': 0, 'B': 1, 'C': 0, 'D': 0} ...

# The same scenario under a comparison strategy
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T2 --strategy no_cascade

# The full comparison: every scenario x strategy, plus the baselines with the same fault (about 7 min)
../.venv/bin/python -m arcade_bench.recovery.compare_recovery        # writes results/recovery_comparison.md

# Kill the whole process mid-run, then resume it
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1 --run-dir /tmp/r1 --kill B:6   # exit 137
../.venv/bin/python -m arcade_bench.recovery.run_arcade --resume /tmp/r1

# Live run with the same model and limits as the baselines (needs an API key; not tried yet)
../.venv/bin/python -m arcade_bench.recovery.run_arcade

# Tests (58, about 2 min; add test_tracker.py test_manager.py test_parallel.py for the whole bench)
../.venv/bin/python -m pytest -q recovery_tests
```

Each run writes `bench/runs/<run_id>/` in the same layout as `run_parallel`:
- `result.json`, `agents/*/` (including Part 1's `states.jsonl`), `manager/` and `combined.patch`;
- `recovery/events.json`: the publish, pull, checkpoint and fault log, with retracted events marked;
- `recovery/summary.json`: per-agent rollbacks, discarded steps and tokens, crashes, wait times, and every plan;
- `recovery/state.json`: the controller's durable state, used by `--resume`;
- `faults/`: what was injected, and when;
- `run_config.json`: the run's settings.

The harness metric `wasted_tokens`, which is `None` in the baselines, is filled with the tokens of discarded steps.

## Results

All runs below are scripted on real TinyDB code with injected faults, and cost nothing; one run per cell. Full
tables, including discarded steps, clean agents' extra work, and missed or unnecessary rollbacks, are in
[results/recovery_comparison.md](results/recovery_comparison.md).

Each cell gives whether the final integrated product passes (all four hidden tests plus regression, golden
snapshots included) and the extra model steps over a fault-free run. The fault-free runs take 27 steps for
T1/T2/T4 and 26 steps for T5/T6.

| Strategy | T1 early catch | T2 late catch | T4 harmless bug | T5 crash before publish | T6 crash after publish |
|---|---|---|---|---|---|
| **arcade** | pass, +9 | pass, +15 | pass, +15 | pass, +1 | pass, +1 |
| no_cascade | pass, +9 | **fail** (missed D) | pass, +9 | | |
| time_cut | pass, +16 | pass, +21 | pass, +21 | | |
| restart_all | pass, +22 | pass, +27 | pass, +27 | pass, +11 | pass, +19 |
| forward_only | **fail** (B's work stays wrong) | **fail** | pass, **+4** | | |
| restart_agent | | | | pass, +3 | pass, +18 |

The same fault injected into A's `flatten` in the baselines:

| Baseline | No fault | `drop_separator` (T1) | `drop_empty_mappings` (T4) |
|---|---|---|---|
| isolated | 1/4 | 0/4 | 0/4 |
| shared | 4/4 | 0/4 | 3/4 |

**Where ARCADE wins, by baseline:**
- **isolated:** final integration fails even without a fault (1/4), because every agent re-implements its
  prerequisites. ARCADE shares versions and integrates 4/4.
- **shared:** it has no recovery, so one bad `flatten` leaves 0/4. ARCADE recovers to 4/4.
- **no_cascade:** wrong when a fault is caught late (T2). D's own snapshot stays wrong because D is never rolled
  back.
- **forward_only:** wrong whenever a consumer's own work was built on the bug (T1, T2).
- **time_cut:** always correct, but redoes clean work. In T1 that is +16 vs +9, with C redoing 5 steps it did not
  need to redo.
- **restart_all:** correct, but the most expensive.
- **restart_agent:** for a crash after publishing (T6), restarting the task retracts its version and cascades to
  everyone (+18). ARCADE resumes from the post-publish checkpoint (+1).

**Where ARCADE loses (T4):** if the bug does not affect anything consumers built, rolling them back is wasted work.
forward_only (+4) and no_cascade (+9) beat ARCADE (+15) there. This is the price of version-level taint; see the
limitations.

## Scenarios and fault injection

All scenarios run four scripted agents on the real TinyDB diamond (`recovery/scripted.py`).

**Faults are injected, not scripted** (`recovery/faults.py`):
- A fault fires once and is remembered on disk, so a replay after a rollback, or a resumed process, produces
  correct code. That is fair to every strategy.
- The same injector works in all three modes. In arcade mode it fires right before A's n-th publish. In
  `run_parallel` it fires at a step boundary once `flatten` exists, through the new `agent_hooks` argument.
- A mutation edits `flatten` precisely when the code looks familiar. Otherwise it wraps `flatten` with the same
  wrong behaviour, so it also works on code a real model wrote.

| Fault | Effect | Who notices |
|---|---|---|
| `drop_separator` | nested keys joined without `sep` (`addresscity`) | A, B, C, D's hidden tests; every golden snapshot taken meanwhile |
| `drop_empty_mappings` | empty nested mappings dropped instead of kept | only A's own hidden test |

**Contamination is real work going wrong.** Every consumer writes a golden snapshot test of its own feature,
computed with whatever upstream code it had at that moment. This is a common agent habit. If the upstream was
wrong, the consumer's own test encodes the wrong behaviour and fails once the upstream is fixed, unless the consumer
redoes it. "Needs" in the scenario table is this ground truth.

**Conflict rule.** On a `utils.py` conflict, D keeps the side it just pulled. It rebuilds `table.py` from B's and
C's specs. Every strategy gets the same rule.

| Scenario | What happens | Needs rollback | Clean |
|---|---|---|---|
| T1 | A@v2 drops the separator; only B pulled it; caught when B publishes | B | C |
| T2 | the same fault, caught late, when D publishes, after B and D built on it | B, D | C |
| T4 | A@v2 drops empty mappings; no consumer's work depends on that | nobody | B, C, D |
| T5 | B crashes before it publishes | B | A, C, D |
| T6 | A crashes after B and C built on its published version | A | B, C, D |

**Strategies** (`recovery/baselines.py`) are simulated approximations of how each kind of system recovers. They
share the same harness, checkpoints and exchange, so only the recovery decision differs.

| Strategy | Semantic fault | Crash |
|---|---|---|
| `arcade` | roll back every agent that transitively built on the bad version; the producer fixes forward | latest checkpoint (always after the last publish): no cascade |
| `no_cascade` | roll back only the direct consumers | as arcade |
| `time_cut` | per-agent C/R, no dependency graph: everyone goes back to before the bad publish | as arcade |
| `restart_all` | everyone restarts from their task start | everyone restarts |
| `forward_only` / `restart_agent` | no rollback; the producer fixes forward (CAID/STORM-style "fix task") | the crashed task restarts from scratch, and its consumers cascade |

## How it plugs into the harness

| Integration point | What Part 3 does there |
|---|---|
| `InstrumentedAgent.step_hooks` | Before every step, in the agent's thread:<br>• apply pending recovery, rollbacks before notices;<br>• wait while held behind an upstream fix;<br>• take a step-boundary checkpoint;<br>• save the conversation, then the controller state.<br>Every publish also gets a checkpoint right after it. |
| The agent's `env` | `ExchangeEnvironment` wraps `RecordingEnvironment` and handles `arcade-publish` and `arcade-pull <TASK>` in-process. Every other command passes through unchanged. Intercepted commands appear in `env.commands` with `"arcade": true`. |
| `agent.run` | `controller.run_agent` replaces it.<br>• After submitting, the thread **parks** instead of exiting, because a later fault can reopen a finished task.<br>• An exception is treated as a crash and recovered by the strategy's crash planner, at most twice per agent. |
| Verification | `HiddenTestVerifier` grades each new version's whole upstream closure with `tasks.grade`, which runs the hidden tests plus regression (golden snapshots included). It blames the earliest failing version and runs on a background worker, outside the controller lock.<br>• `gate` (default): a pull waits until the producer's latest version is verified.<br>• `optimistic`: versions are pullable at once, and recovery cleans up afterwards. |
| Part 1 tracker → Part 2 manager | The tracker stays the manager's only source of state events. `tracking.TrackerBridge` maps blocked pulls, holds and parked agents to `tracker.waiting_on_agent(...)`, and calls `finish()` only when the run is quiescent. It also absorbs files written by pulls and restores (`observer.end(observer.begin())`), so they are not credited to the agent's next command. |
| Manager snapshot | `ManagerView` reads `snapshot.json` (schema v1): failed tasks, DAG descendants, a recovery order ranked by Part 1's cost and token metrics, and the task-level redo set. |
| Final product | `GitExchange.integrate` merges the sink's latest version, then every producer's latest version as a final pull. A producer's fix therefore reaches the product even when its consumers were never rolled back. Strategies that skip rollback fail only when a consumer's *own* work is wrong. |

### Durability: resuming after the process dies

Every agent step saves its conversation, `steps.json` and `commands.json`. Then the controller atomically rewrites
`recovery/state.json`: the event log, versions, pending recovery directives, holds, and verifier results.
`--resume RUN_DIR` rebuilds the run from these files:

- **Agents.** An agent that had submitted, with nothing pending, parks again. An agent with a recovery already
  scheduled gets that recovery. Every other agent goes through the normal crash path, back to its latest checkpoint.
  A retracted publish would therefore still cascade correctly.
- **Manager.** The old journal moves to `manager.pre-crash-N/` and is replayed into a fresh manager. Open states are
  closed as `interrupted`.
- **Trackers.** They continue the same `states.jsonl` with their counters carried over.
- **Verifications** that were in flight are queued again.

`test_resume.py` kills a run with `os._exit` in the middle of a recovery, then resumes it. It checks that the run
passes, that A still fixes forward, and that no event is rejected.

### Recovery model in brief

- **Checkpoint.** A git commit of the worktree, built from a private index and kept alive by a run-scoped ref
  (`refs/arcade/<run_id>/…`). HEAD and the index are not touched. Together with the commit, a checkpoint records
  `msg_index`: mini-swe-agent's message list is append-only, so restoring the conversation means truncating it
  there. A rollback rewinds the conversation but not `n_calls` or `cost`.
- **Pull.** `git merge-tree` three-way merges the producer's latest unblocked version into the consumer's worktree.
  The merge base is the consumer's previous pull of that producer, or the base commit if there is none. Real
  conflicts are left as markers and reported.
- **Planner** (`planner.py`, pure).
  - It computes the greatest consistent cut over the event log, cascading over tainted versions to a fixpoint.
  - It holds agents until the producers they depend on republish.
  - It orders recovery upstream first, then by larger lost work.
  - It is tested against a brute-force oracle with property tests.

## Questions for the team

1. **Who owns publish and pull?** For now it lives in `recovery/exchange.py`.
   - *Ellie:* should the manager record publish and pull events, or should it read Part 3's `events.json`?
   - *Ellie:* is the `agent_hooks` argument on `run_parallel` acceptable, or would you rather expose another hook point?
2. **`done` is terminal in both the manager and the tracker.** I worked around this without touching either file: a
   parked agent is reported as `waiting_agent`, and as `done` only at the end. The alternative is a "reopen task"
   operation in both.
3. **Part 1 tracker** (*Marilyn*).
   - **Absorbing foreign changes.** A named `WorkspaceObserver.absorb()` would replace the bridge's
     `observer.end(observer.begin())`. Without either, pulled code is credited to the consumer's next command:
     `test_tracking.py` shows a read-only `cat` counted as +19 lines.
   - **Complexity delta.** It compares touched files with the base commit, so for a file an agent both pulled into
     and edited, it includes the pulled code.
   - **Arcade commands.** `arcade-publish` and `arcade-pull` are not counted in `commands`.
4. **Fault injection** (*Marilyn*).
   - `recovery/faults.py` now covers semantic faults in all three modes, and in-process and whole-process crashes.
     Should the harness adopt it, or do you have your own plan?
   - Which further TinyDB faults should we add?
5. **Priority metrics** (*Michela, Marilyn*). Recovery order ranks work at stake by Part 1's `cost_usd`, then
   `tokens_total` (and `estimated_lost_cost`, if anyone reports it). Should complexity or DAG position weigh in?
6. **Verification policy.**
   - Today the verifier is the hidden tests, which is an oracle. A real deployment would verify with the agents' own
     tests, or with tests written by a reviewer agent.
   - `gate` vs `optimistic`: which should the evaluation use?
7. **Checkpoint frequency.** Today there is one at every step, which costs about 90 ms against model steps of
   seconds, plus one after every publish. `checkpoint_every=N` reduces it.

## Known limitations

- **Live mode has not been run.** The prompt (`run_arcade.arcade_prompt`) is written, but there is no API key on
  this machine yet.
- **Version-level taint over-rolls back** when a consumer pulled a bad version but its own work does not depend on
  the bug (T4). A finer, file-level taint is possible future work.
- **One run per cell.** The scripts are deterministic, but thread timing can shift step counts by one or two for
  strategies that roll agents back mid-task.
- **Resume caveats.**
  - Part 1 line counts from the state interval that was open when the process died are lost.
  - An agent that the manager had already marked `done` cannot be reopened after a resume.
- **Paths must not contain `:`.** The harness puts the workspace on `PYTHONPATH`, and a colon splits it.
- **Hold timeout.** A held agent is released when its producer gives up (parks without republishing) or after
  `wait_timeout_s`.
