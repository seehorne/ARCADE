# Part 2: agent manager/controller

The manager is the control-plane boundary between individual-agent tracking
(Part 1) and crash recovery (Part 3). It collects state-change events, checks
them against the task DAG, maintains task ownership, and records decisions,
handoffs, and shared code versions. Part 3 handles Git operations and recovery
policy.

## Design and implementation plan

The implementation follows four layers:

1. **Ingest:** accept the Part 1 wrapper's state start/end events and reject
   unknown agents/tasks, invalid transitions, and out-of-order timestamps.
2. **Aggregate:** calculate state durations and per-file line totals, and retain
   each agent's current state, wait information, and task result.
3. **Decide and coordinate:** use direct DAG dependencies to classify waits and
   expose readiness; validate task assignments; move ownership only through an
   approved, completed handoff.
4. **Export:** append events, decisions, and transfer updates to JSONL and
   atomically replace a versioned snapshot for Part 3.

The code is in `arcade_bench/manager.py`, its focused tests are in
`test_manager.py`, and `run_parallel.py` connects it to benchmark runs.

```text
Part 1 wrapper/log
        |
        | StateEvent (start/end)
        v
  AgentManager -------- task DAG
    |      |                 |
    |      +-- decisions ----+  wait classification/readiness
    |      +-- transfers        two-phase ownership changes
    |
    +-- events.jsonl
    +-- decisions.jsonl
    +-- transfers.jsonl
    +-- snapshot.json ------> Part 3 recovery policy
```

## Part 1 event contract

All timestamps must include a timezone. They are normalized to UTC. A normal
state change is an `end` event for the old state followed by a `start` event for
the new state. A `start` of `done` ends the current attempt. To resume work,
emit `kind: "reopen"` with `state: "done"` and a reason in `details`, then start a
new interval. The reopen event clears the current result and completion time.
The prior completion and cumulative activity remain in the audit history.

The five accepted states are:

| Value | Meaning |
|---|---|
| `working_codebase` | Work that can change repository files |
| `waiting_agent` | Explicit wait on another agent |
| `waiting_io` | Wait on a tool, process, network, or other I/O |
| `done` | Agent has finished its current task |
| `working_non_codebase` | Work outside the repository |

A start event:

```json
{
  "agent_id": "agent-b",
  "task_id": "B",
  "kind": "start",
  "state": "waiting_io",
  "timestamp": "2026-11-29T01:10:00-05:00",
  "details": {"resource": "test process"}
}
```

The manager compares a waiting task with the DAG. If an upstream task is not
finished, it classifies the wait as `dependency` and supplies both
`blocking_tasks` and their current `blocking_agents`. Otherwise it preserves an
explicit agent wait or classifies the event as I/O. This is derived information;
the manager never rewrites the original Part 1 event.

The end of a codebase-work interval carries the wrapper's file deltas:

```json
{
  "agent_id": "agent-a",
  "task_id": "A",
  "kind": "end",
  "state": "working_codebase",
  "timestamp": "2026-11-29T01:11:08-05:00",
  "details": {
    "files": [
      {"path": "tinydb/utils.py", "added": 12, "deleted": 2}
    ]
  }
}
```

Part 1 may put any current scalar or structured measurements under
`details.metrics`, for example `{"complexity": 4, "progress": 0.75}`. The
manager retains the latest value of each metric in both the agent and task
snapshot. It does not assign recovery meaning or priority to those values.

For `waiting_agent`, `waiting_io`, and `working_non_codebase`, the manager
computes elapsed time from the paired timestamps. The wrapper may log its own
duration for diagnostics, but manager calculations do not trust a duplicated
value. Starting a second state before ending the first, ending the wrong state,
ending `done`, or sending time backwards raises `ManagerError` and does not
mutate manager state.

## DAG decisions

The constructor takes `task -> direct dependencies` and optionally
`agent -> task` initial assignments. It rejects missing dependency nodes,
self-dependencies, cycles, duplicate task owners, and agents owning multiple
unfinished tasks.

The manager records these decision types:

| Decision | Created when |
|---|---|
| `assignment` | An initial owner is accepted |
| `wait_classification` | A wait begins |
| `task_finished` | An agent enters `done` |
| `task_reopened` | Recovery reactivates a finished task |
| `task_ready` | Every direct dependency satisfies the active readiness policy |
| `task_blocked` | A prerequisite loses readiness through verification or withdrawal |
| `task_result` | A test or later verification succeeds/fails |
| `transfer_request` | A transfer is accepted or rejected |
| `transfer_complete` / `transfer_cancel` | A reserved handoff terminates |

Every decision includes an ID, timestamp, outcome, plain-language rationale,
and structured context. `done` marks the end of an attempt, and
`record_task_result` attaches final grading. In the isolated and shared
baselines, finished prerequisites satisfy the DAG until grading fails them.

## Shared code in Arcade mode

The manager records each publication with the task, publishing agent, version
ID, changed paths, and sequence. The recovery controller asks the manager to
select a version, merges that exact version through Git, then records the
consumer's pull. A merge that leaves conflict markers still counts as a read.
Recovery withdraws affected publications and marks rolled-back pulls as
retracted. Their records remain in the snapshot.

Each publication begins as `pending`. Passing tests make it `available` and
failing tests make it `withdrawn`. Verification records distinguish
`pending`, `unchecked`, `passed`, `failed`, `error` (the grader raised), and
`inconclusive` (testing stopped at an upstream failure). The verifier reports
results for the exact versions it tested, including upstream versions. Results
can arrive while the task is still running and a late result cannot restore a
withdrawn publication.

In gate mode, pulls wait while the newest candidate has a scheduled check
pending. Optimistic mode can share versions before their tests pass. Scripted
runs can also explicitly leave selected publications unchecked so a fault can
be detected downstream. In all Arcade runs, a task's DAG dependencies are
ready when each direct prerequisite has at least one available, verified version.
Withdrawing the last verified version makes the prerequisite a blocker again.

## Recovery decisions and reopening

Part 3 computes the affected agents, restore points, versions to withdraw, and
upstream dependencies to wait for. Part 2 adopts the plan, blocks sharing,
records the holds, and decides when to release them. The runner applies the
checkpoint restores and notices at step boundaries.

| Decision | What it records |
|---|---|
| `recovery_plan` | Fault, restore points, fix-forward agents, versions withdrawn, and reads retracted |
| `sharing_paused` | Task whose next share must be a verified replacement published after the plan |
| `recovery_pause` | Agent held for upstream replacements and the required publication sequences |
| `sharing_resumed` | Exact replacement version that passed verification |
| `recovery_resume` | Hold released after verification, upstream exhaustion, or timeout |
| `recovery_cancelled` | Hold cleared because its agent exited |

The verification requirement for a recovery replacement applies in every
sharing mode. The runtime schedules these checks even in selective runs.
An exhausted or timed-out wait can release a consumer to do other work.
The producer's sharing block stays in force until a replacement passes.

A submitted agent is `done` in the manager while its thread parks. If recovery
schedules more work, the tracker emits the reopen event and the agent can
submit again. `AgentManager.reopen_task(task_id, reason=...)` provides the same
transition for callers that manage their own event stream.

## Task-transfer protocol

Transfers are intentionally two phase so a request cannot silently change the
authoritative owner.

1. `request_transfer(...)` verifies that the source owns an unfinished task,
   no other transfer reserves it, and the target has no unfinished task. An
   approved request reserves the task but leaves the source as owner.
2. The source ends its active state and produces a handoff record. The handoff
   should identify a checkpoint/workspace, touched files, and any notes needed
   by the recipient.
3. `complete_transfer(...)` requires that non-empty handoff, atomically changes
   ownership, releases the source, and makes the target ready for a new Part 1
   state. `cancel_transfer(...)` releases the reservation without changing the
   owner.

Rejected requests and all later status changes are journaled. The manager
coordinates metadata; the checkpoint/recovery layer remains responsible for
actually making file contents available to the target.

## Recovery snapshot contract

`snapshot.json` has `schema_version: 2`. Part 3 also accepts v1 snapshots
for task-level analysis. Version 2 adds the sharing fields below and
`latest_verified_version` on each task.

| Field | Recovery-relevant contents |
|---|---|
| `agents` | Current task/state, state age, accumulated durations, file deltas, latest Part 1 metrics, wait classification and recovery hold |
| `tasks` | Dependencies, blockers, owner, status, verification result, sharing pause, active transfer, activity totals and latest metrics across owners |
| `readiness_policy` | `verified_versions` in Arcade mode or `task_completion` in the baselines |
| `versions` | Records keyed by version ID, each with verification, availability, and withdrawal reason |
| `pulls` | Ordered reads with consumer, task, exact version, and retraction status |
| `next_actions` | Ready unassigned tasks, dependency-blocked agents, available agents |
| `decisions` | Full decision history and rationale |
| `transfers` | Latest state and handoff for every transfer |
| `event_count`, `decision_count`, `transfer_count` | Completeness/audit counters |

Task status is one of `blocked`, `ready`, `active`, `transferring`, `completed`,
or `failed`. Part 3 can combine this graph and activity data with its own
priority/complexity policy. Part 2 deliberately does not encode recovery order,
retry limits, checkpoint selection, or restart mechanics.

## Persistence and concurrency

The manager is safe for calls from concurrent runner threads. Each accepted
event receives a monotonic manager sequence number. JSONL files are append-only
and flushed on every record. Every accepted event, assignment, result, or
transfer update refreshes the snapshot through a temporary file and atomic
rename. Publication, verification, and pull updates do the same. Arcade saves
the version, pull, hold, and recovery decision records alongside the timeline in
`recovery/state.json`, using the same sequence numbers for version events and
checkpoints. On resume it restores those records with the timeline. For older
runs, it imports records from the recovery log and verifier cache. Imported
records retain their original sequence numbers and receive timestamps at
import. A benchmark run writes:

```text
bench/runs/<run_id>/manager/
├── events.jsonl
├── decisions.jsonl
├── transfers.jsonl       # created when a transfer is attempted
└── snapshot.json
```

The current parallel harness uses lifecycle-level events to exercise the
manager without changing baseline scheduling. Its hash observer can identify
files seen changing, but shared-directory edits are not safely attributable to
one agent and therefore do not invent line counts. The Part 1 wrapper should
send the `details.files` structure above when its attribution is available.

## Verification

From `bench/`:

```bash
../.venv/bin/python -m pytest -q test_manager.py
../.venv/bin/python -m pytest -q test_parallel.py test_manager.py
```

The tests cover the strict lifecycle, DAG wait classification, aggregation,
verification failures, two-phase transfer success/rejection, journal output,
snapshot schema, concurrent runner integration, and invalid DAGs.
