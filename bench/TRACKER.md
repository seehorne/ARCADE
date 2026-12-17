# Part 1: agent tracker

`arcade_bench/tracker.py` wraps each agent and logs every **state change** as two
entries: `end` for the old state and `start` for the new one. Entries go to
`agents/<task>/states.jsonl` and to the Part 2 manager (`AgentManager.ingest`),
using the event format in [MANAGER.md](MANAGER.md).

## Log entries

| State | Start | End |
|---|---|---|
| `working_codebase` | command | lines added/deleted per file |
| `waiting_agent` | agent waited on | elapsed time |
| `waiting_io` | resource (pytest, pip, ...) | elapsed time |
| `working_non_codebase` | command | elapsed time |
| `done` | exit status, error | — |

Start and end entries include a timestamp and cumulative `metrics`. End entries
also include the tokens spent in that state. If recovery reactivates a submitted
task, a timestamped `reopen` entry records the reason before a new state starts.

## Metrics

| Group | Keys |
|---|---|
| Tokens/cost | `tokens_input`, `tokens_output`, `tokens_cache_read`, `tokens_cache_creation`, `tokens_total`, `cost_usd` |
| Progress | `model_calls`, `commands`, `failed_commands` |
| Code size | `files_touched`, `lines_added`, `lines_deleted` |
| Complexity | `code_complexity_touched`, `code_complexity_delta` (AST complexity of touched `.py` files) |
| Dependency graph | `dag_upstream_tasks`, `dag_downstream_tasks`, `dag_direct_dependents` |

Part 1 reports these values. Part 3 decides how to weight them for recovery.

## How states are detected

- **From command text.** File-writing commands count as codebase work, as do
  read-only commands like `grep`. Tests, installs, network calls, and `sleep` are
  I/O. `echo`, `which`, and `cd` outside the repo are non-codebase work.
- **Observed file changes override the guess.** If a command changed files, it
  counts as codebase work.
- **Waiting on an agent is explicit:** `with tracker.waiting_on_agent("A"): ...`.
  The manager also flags any wait on an unfinished upstream task.
- **A model step's time and tokens** go to the state of the command it produced.

## Shared workspace

Each line change is counted once, for the command that first sees it. If
another agent's command overlapped, the entry is marked `attribution: "ambiguous"`.

## Limitations

- State detection is heuristic; pass `classifier=` to replace it.
- An agent that raises an error still logs `done`, with `error` set.
- `run_single` is not tracked yet.

## Test

```bash
cd bench && ../.venv/bin/python -m pytest -q test_tracker.py test_manager.py test_parallel.py
```
