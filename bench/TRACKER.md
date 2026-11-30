# Part 1: individual agent tracking

Agent tracking = **wrapper + log**. `arcade_bench/tracker.py` wraps each agent,
detects state changes, and on every change writes an `end` entry for the old state
and a `start` entry for the new one. Entries go to the agent's own log
(`agents/<task>/states.jsonl`) and to the Part 2 manager (`AgentManager.ingest`),
using the event contract in [MANAGER.md](MANAGER.md).

```text
mini-swe-agent step ──on_step──┐
                               v
env.execute(cmd) ──> AgentTracker ──StateEvent──> AgentManager (Part 2) ──> snapshot.json (Part 3)
                       |    ^
                       |    └── WorkspaceObserver (per-file line deltas, one per directory)
                       └──> agents/<task>/states.jsonl
```

## States and log entries

| State | Start entry | End entry |
|---|---|---|
| `working_codebase` | timestamp, triggering command | per-file `added`/`deleted` lines (`details.files`), `attribution` |
| `waiting_agent` | timestamp, `waiting_on_agent`, reason | elapsed seconds |
| `waiting_io` | timestamp, `resource` (pytest, pip, sleep, ...) | elapsed seconds |
| `done` | timestamp, `exit_status`, `error` | none (terminal) |
| `working_non_codebase` | timestamp, command | elapsed seconds |

Every end entry also has `commands` (commands in the interval) and `tokens`
(tokens, cost, and model calls spent in the interval). Every entry has cumulative
`details.metrics`, which the manager keeps as the latest values in its snapshot.

## How states are detected

- **Commands** are classified before they run (`classify_command`). Anything that
  may write files is `working_codebase`. Test, install, network, and sleep commands
  are `waiting_io`. Shell builtins such as `echo` and `which`, and `cd` outside the
  repo, are `working_non_codebase`. Read-only repo inspection counts as codebase work.
- **Observed file changes win.** If a command classified as I/O or non-codebase
  changed repo files, the tracker switches to `working_codebase` and counts
  `reclassified_commands`.
- **Waiting on another agent** is explicit: `with tracker.waiting_on_agent("A"): ...`.
  Part 2 also reclassifies any wait as a `dependency` wait when the DAG says an
  upstream task is unfinished.
- **Time attribution:** a model step's thinking time and tokens belong to the state
  of the command that the step produced. The transition is back-dated to the start of the step.
- Consecutive commands in the same state produce no events. Only changes are logged.

## Metrics (`details.metrics`)

| Group | Keys | Use |
|---|---|---|
| Progress | `model_calls`, `commands`, `failed_commands` | How far along the agent is |
| Tokens/cost | `tokens_input`, `tokens_output`, `tokens_cache_read`, `tokens_cache_creation`, `tokens_total`, `cost_usd` | Work that would be lost if the agent crashed now |
| Code size | `files_touched`, `lines_added`, `lines_deleted` | How much the agent has changed |
| Code complexity | `code_complexity_touched`, `code_complexity_delta` | McCabe-style AST complexity of touched `.py` files, and change from baseline |
| DAG position | `dag_upstream_tasks`, `dag_downstream_tasks`, `dag_direct_dependents` | Static priority signal: how many tasks a failure blocks |

Part 1 only reports these. Part 3 decides how to weight them.

## Shared-workspace attribution

Each directory has one `WorkspaceObserver`. Every line change is reported once,
to the first command that finishes after the change. If another agent's command
was running during that window, the interval is marked `attribution: "ambiguous"`
instead of `"exclusive"`. In isolated mode, attribution is always exclusive.
Complexity is measured per file, so in shared mode it also includes other agents'
edits to the same file.

## Known limits

- Classification uses heuristics over shell text. `classifier=` accepts a replacement.
- A crash mid-command leaves the pre-classified state open. Part 2 shows it as
  the active state with growing `current_state_elapsed_seconds`.
- `run_parallel` still emits `done` when `agent.run` raises (with `error` set), so
  Part 2 grading continues. Part 3 may prefer to treat errored agents as crashed.
- `run_single` is not wrapped yet.

## Tests

```bash
cd bench
../.venv/bin/python -m pytest -q test_tracker.py test_manager.py test_parallel.py
```
