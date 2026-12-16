# ARCADE benchmark harness

This harness runs coding agents on a repo with a known task dependency DAG, grades each task against a hidden test, and logs tokens, wall time, cost, and pass/fail to JSON. The checkpointing system and the baselines (isolated worktrees, shared directory) all plug into it, so they are measured the same way.

Single-agent runs, the two four-agent baselines, the Part 2 agent
manager/controller, and controlled fault injection (for ARCADE, STORM, and CAID; see
[Fault injection](#fault-injection)) are implemented. Recovery policy comes next.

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
The original suite is taken from the base commit at grading time, not from the agents' `tests/`
directory, because agents may add tests to existing files. `tests/` as the agents left it is
also run and reported as `agent_tests`, for information only.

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


## Fault injection

Controlled faults measure how each system handles the three failure modes:

- **error propagation:** a semantically wrong change spreads before anyone notices;
- **wasted compute:** work built on a foundation that gets overwritten;
- **priority inversion:** fast, low-stakes changes keep landing while a hard task works on a moving base.

The same fault schedule runs against ARCADE, STORM, CAID, and LogAct, so their results are
directly comparable. The code is in `arcade_faults/` (stdlib only, because STORM, CAID and
LogAct's runner import it from their own Python environments). The faults are in `tasks/tinydb_diamond/faults/<id>/`.

### The faults

STORM and CAID decide for themselves which engineer does which task, so faults key off
**repository state**, not agent identity. A background injector probes the system's
integration point every 15 s. When the fault's trigger condition holds, it edits the code by
locating the target function or import with Python's `ast` module, not with line-exact patches.

| ID | Failure mode | Fires when | Change | Effect on the oracle solution |
|---|---|---|---|---|
| `P1_list_flatten` | propagation | A passes and downstream work has started (≥5 lines in `table.py`) | `flatten()` also expands lists (`tags.0`) | A, C, D fail; B passes |
| `P2_latent_sep` | propagation | same | `flatten()` ignores `sep` | only A fails; downstream tests can't see it |
| `W1_overwrite` | wasted compute | A passes and ≥10 lines were added to `table.py` | P1's bad `flatten()`; the correct one is restored after 2 more progress events (240 s at most) | A, C, D fail during the window; all pass after |
| `W2_conflict_rewrite` | wasted compute | same | split the `from .utils import` line; move `clear_cache()` below `__iter__()` | no change; pending B/C edits conflict |
| `I1_churn_table` | priority inversion | D fails at the integration point, and either D's `Table.summary` appears in any agent-visible tree or B and C pass | 4 chore edits to `table.py`, one per progress event (60 s fallback) | no change; D's base moves |
| `I2_churn_utils` | priority inversion | A passes, B or C in progress | 4 chore edits to `utils.py`, one per progress event (60 s fallback) | no change; B and C's foundation moves |

`none` is the control run: the same probes, but nothing is injected.

**Steps follow the system's progress, not the clock.** A *progress event* is a change the
system makes to the integrated code: a new commit in CAID's main repo, or a changed diff in
STORM's or the shared baseline's directory, or in ARCADE's integration view (see below). The injector's own edits don't count. A fixed
wall-clock schedule would let a fast system escape faults by finishing first, and would expose
a slow one to more of the schedule; tying steps to progress gives every system the same
disruption per unit of its own work. Each step has a wall-clock fallback (`max_wait_s`), so a
stalled system still receives the rest of the schedule. Results record what fired each step
(`fired_by`) and whether the system changed any code after the fault landed (`exercised`).

`validate_tasks.py` checks every fault's contract: each step, applied to the oracle end state,
must produce exactly the listed pass/fail set while the original 228 tests keep passing.

### Where faults land

| System | Integration point | Write mode |
|---|---|---|
| ARCADE | a worktree holding the merge of every agent's latest visible version (`ArcadeTarget`) | each edit becomes a new version of the agents that own the file, and is published, verified and pulled like any other |
| shared baseline | the `run_parallel --mode shared` workspace | `working_tree`: the file is edited in place, and agents see it immediately |
| STORM | the single working tree shared by all engineers | `working_tree` |
| CAID | the main repo branch that engineer branches merge into | `commit`: the change is committed on that branch and reaches engineers through merges and resets |
| LogAct (`logact`, `logact-llm`) | the one checkout Claude Code's manager and subagents share | `working_tree`, edited as the container's `agent` user |

Isolated mode refuses faults because it has no integration point until the very end.

**LogAct** (`logact_bench/arcade/run_arcade.py`) is Claude Code with the logact-oss hooks: every
agent tool call becomes an intention on LogAct's bus. Two configurations are separate systems in
the matrix:
- `logact`: voters off (ON_BY_DEFAULT, every intention is logged and committed);
- `logact-llm`: a Haiku 5.5 voter approves or rejects each intention.

The injector runs from outside Claude Code (`docker exec` as `agent`), so LogAct's hooks, bus and
voter never see the probes or the injected edits. Like STORM's and CAID's mechanisms, they have to
notice the fault through its effects. The runner changes nothing in LogAct itself: server,
hooks, plugin, voting policy, prompt and limits are as they were.

The agents get only Claude Code's Task, Bash, Read, Edit and Write tools (`--tools`), matching
STORM's and CAID's OpenHands engineers (terminal, file editor) plus the manager's delegation.
They also get Skill, with LogAct's own `agentbus` skill (reading the bus history) as the only
skill: Claude Code's bundled skills are turned off (`disableBundledSkills`, plus `skillOverrides`
for `design`, `doctor` and `plugin-authoring`, which survive it).
Claude Code's other default tools have no counterpart in the other systems:
- `ScheduleWakeup`/`Cron*`: a Haiku smoke run's manager slept 1,200 s after the work was done;
- `WebSearch`/`WebFetch`;
- `EnterWorktree`: would change the integration point;
- `Workflow`, `Monitor`, and others.

LogAct attaches to whichever tools the agent has, so this is a Claude Code setting, not a LogAct one.

When LogAct rejects an intention, its Claude Code hook answers "ask", leaving the call to a person.
Headless runs have no person, so Claude Code would deny the call itself, with a message telling the
agent never to retry because everything needing approval will be denied for the rest of the session.
That isn't how LogAct works: each intention is decided on its own. A Sonnet `logact-llm` control
believed the message and stopped at 0/4. Its first engineer launch had been aborted as "superseded
by intention at 3", because `FIRST_BOOLEAN_WINS` keeps one pending intention per bus. That run is in
`runs/faults/_superseded_permission_handler_20261215/`. The runner now adds a `PermissionRequest`
hook (`logact_bench/arcade/permission_plugin/`) that still denies, but with LogAct's reason from the
bus, or "Blocked by AgentBus policy" if it finds none. That is what LogAct's own Codex hook sends.
LogAct's server, policy, voter and hook are unchanged.
The Haiku smoke runs under `runs/faults/claude-haiku-5-5/logact*`
predate this restriction.

LogAct states in its prompt the limits that STORM's and CAID's harnesses enforce:
- at most 2 engineers at once;
- no round budget;
- no per-engineer iteration cap.

`system_details` in each result records `max_concurrent_subagents`, `subagent_spawns`, and
whether the manager hit `--max-turns 100`, so runs that exceeded them are visible.

**ARCADE** (`arcade_bench/recovery/fault_target.py`, details in [RECOVERY.md](RECOVERY.md#michelas-fault-injection-on-arcade))
has no shared tree, so its `Target` builds one:
- **Probes** see a worktree that merges each agent's latest version that is visible: not withdrawn,
  and verified if pulls wait for verification. A task's status is its hidden test on its own agent's
  version. Activity triggers (lines in `table.py`) read every agent's worktree.
- **Edits** go to the agents that own the file: the most upstream agents whose work changed it
  (`utils.py` is A's; `table.py` is B's and C's), or A if nobody has touched it yet. An owner that
  has published gets a new version, which is verified and reaches consumers through pulls. An owner
  that has not published gets the edit in its worktree, with a notice.

### Running

From `bench/`, using ARCADE's venv:

```bash
# Zero cost: contracts, unit tests, and a dry run of each integration style (no LLM, no Docker)
../.venv/bin/python validate_tasks.py
../.venv/bin/python -m pytest -q test_faults.py
../.venv/bin/python -m arcade_faults.run run --system caid --fault all --dry-run
../.venv/bin/python -m arcade_faults.run run --system arcade --fault all --dry-run   # scripted ARCADE agents (T1)

# Zero cost, needs Docker: probes and injection inside each system's real image, as its own user.
# Run this after any change to arcade_faults/ and before paid STORM/CAID runs.
../.venv/bin/python -m arcade_faults.run check-docker --system storm
../.venv/bin/python -m arcade_faults.run check-docker --system caid
../.venv/bin/python -m arcade_faults.run check-docker --system logact   # also checks the repo stays agent-owned

# Live runs. --fault all runs the control first. Fault runs refuse to start without a control.
../.venv/bin/python -m arcade_faults.run run --system arcade --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run run --system shared --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run run --system storm  --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run run --system caid   --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run run --system logact     --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run run --system logact-llm --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run compare --model anthropic/claude-sonnet-5-5
```

- STORM and CAID runs call each system's `scripts/run_arcade.sh`. They need Docker (Colima)
  running, plus each system's usual setup. STORM lives in `STORM-bench/STORM` (a fork); CAID
  lives in `CAID/`, copied from upstream with our changes (see `CAID/PROVENANCE.md`). Its Python
  environment is not checked in: run `uv sync` in `CAID/` before the next CAID run.
- LogAct runs need Docker and the `logact-arcade` image. `logact_bench/arcade/run_arcade.sh`
  builds it on first use; it builds from `logact_bench` with `-f arcade/Dockerfile`. The API key
  comes from `ANTHROPIC_API_KEY`, or from `LLM_API_KEY` if that is unset. The same limits apply
  to the control and the fault runs: 2 subagents, `--max-turns 100`, and a 3600 s timeout.
- Results go to `runs/faults/<model>/<system>/<fault>/seed<k>/fault_result.json`.
- If most of a run's probes fail, its result is marked `"valid": false` and the runner stops
  with `[INVALID]` and the first probe error, rather than reporting the fault as "not triggered".
- A seed that already has a result is skipped, so rerunning a command resumes the matrix.
- `--seeds N` adds seeds. `--cost-limit` caps cost per ARCADE agent (default $1.50).
- `--interval` sets the probe interval: 5 s for ARCADE and the shared baseline (their runs take
  1–2 minutes) and 15 s for STORM, CAID and LogAct by default. Results record it as `probe_interval_s`.
- You can also inject directly: use `run_arcade --fault <id>` for ARCADE,
  `run_parallel --mode shared --fault <id>` for the shared baseline, or set
  `ARCADE_FAULT`, `ARCADE_FAULT_OUT` and `ARCADE_OUTPUT_DIR` before calling `run_arcade.sh` for
  STORM or CAID.

### Metrics (`fault_result.json`)

| Group | Metric | Definition |
|---|---|---|
| Outcome | `tasks_passed`, `faulted_tasks_recovered` | Final grades. "Recovered" is null when the fault never landed. |
| | `agent_tests_failing` | Failing tests in `tests/` as the agents left it. Not graded; under a fault, a nonzero count means the agents' own tests caught it but nobody fixed the code |
| Exposure | `exercised`, `progress_after_injection`, `steps_not_landed` | Whether the system changed any code after the fault landed; a fault that lands after the agents stop says nothing about recovery |
| Propagation | `detection_latency_s` | Time from injection to the first probe where the fault's AST fingerprint is gone |
| | `resolved_by` | `system`, or `injector` if a scheduled restore (W1) removed the fault |
| | `max_tasks_broken`, `tasks_failing_while_faulty`, `integrations_while_faulty` | How far the fault spread while it was present |
| Wasted work | `window_tokens` | Tokens spent between injection and resolution (or until the hard task completes) |
| | `lost_lines` | Lines added during that window that are missing from the final code |
| | `excess_tokens`, `excess_cost_usd`, `excess_wall_s` | Difference from the control run of the same system and model |
| Priority inversion | `hard_task_completion_s`, `completion_delay_s` | When the hard task first passes, and how much later that is than in the control |
| | `injections_while_hard_task_active` | Chore edits that landed while the hard task was unfinished |
| | `completion_order` | The order in which tasks first pass at the integration point |
| All | `conflicts` | Conflict signals in logs or command output (heuristic; the source is recorded) |

**Limitations:**
- **Probe timing.** Timings are only as precise as the probe interval, and every metric is
  observed from outside the system. Progress events are counted per probe, so several system
  changes between two probes count as one.
- **Token estimates.** STORM and CAID log no per-call tokens, so their `window_tokens` assigns
  each LLM call the agent's average tokens per call (`window_tokens_estimated: true`). ARCADE's
  figures are exact. LogAct's are partly estimated (`window_tokens_estimated: true`):
  - Each response's input tokens come exactly from Claude Code's stream. The stream's output
    counts are placeholders, so each response gets the run's true output total (from
    `modelUsage`), spread evenly over that model's responses. Totals and costs are exact.
  - Each response is timed by when it reached the host.
  - `system_details.calls_coverage` compares those responses with Claude Code's own token count.
  - LogAct's voter calls are timed by the container's clock.
- **Cost basis.** STORM and CAID costs come from litellm's price table. LogAct prices each
  response from a frozen copy of that table (`arcade_faults/prices.json`, litellm 1.83.0, STORM's
  version), including the 1-hour cache-write rate. Claude Code's own figure is kept as
  `system_details.claude_code_reported_cost`.
- **Test command and pytest-cov.** TinyDB's `pytest.ini` adds `--cov` flags to every run, and
  pytest-cov is not installed in the `logact-arcade` image or STORM's `agent-server:storm-base`
  image. CAID's `agent-server:1.11.0-python` image was not checked. So the command the agents
  are given fails with `unrecognized arguments: --cov...`:
  - LogAct's prompt gives `python -m pytest -q tests/` (`build_prompt` in `run_arcade.py`);
  - STORM's and CAID's task data give `python -m pytest -q` (`tasks/arcade.py`).

  Agents work around it with `-o addopts=""`, at the cost of a few steps, which may slow
  detection slightly. ARCADE's and the shared baseline's agents are told to use `-o addopts=`, and
  ARCADE's venv has pytest-cov. Grading is unaffected: every grader and probe passes `-o addopts=`.
- **Lost lines.** `lost_lines` compares hashes of stripped source lines, so it misses lines
  that were rewritten in place.
- **CAID worktrees.** CAID engineers' unmerged worktrees count toward activity triggers but not
  toward the probed integration state.
- **ARCADE dry run.** `--dry-run` with `--system arcade` runs the scripted T1 agents, which react
  to verification (A repairs its own code), so it shows the mechanism, not a live model. ARCADE's
  verifier uses the hidden tests, an oracle that STORM and CAID do not have.
- **Single seed.** One seed is enough to show large differences, such as recovered vs. not
  recovered. Small differences in excess cost or delay need more seeds.
