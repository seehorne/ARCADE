# ARCADE
ARCADE: Agent Recovery and Checkpointing Across Dependent Executions. CSE585 F'26

## Authors
Ruiqi Chen [(ruiqich)](mailto:ruiqich@umich.edu), Michela Marchini [(mchini)](mailto:mchini@umich.edu), Marilyn Rego [(mrego)](mailto:mrego@umich.edu), Ellie Seehorn [(seehorn)](mailto:seehorn@umich.edu)

## Overview
When several coding agents work on one repository in parallel, their tasks depend on each other, and one
agent's mistake can silently spread to every agent that builds on it. Git commits and fixed-interval
checkpoints were designed for human developers, and with agents they lead to three failure modes:

- **Error propagation:** a wrong change spreads to other agents before anyone notices.
- **Wasted compute:** work built on code that later changes has to be redone.
- **Priority inversion:** fast, low-stakes changes keep landing while the hardest task works on a moving base.

ARCADE is a checkpointing and recovery system for parallel coding agents. It treats the shared codebase
as a dependency graph between tasks and is built in three parts:

| Part | What it does | Docs |
|---|---|---|
| 1. Tracker | Wraps each agent and logs every state change (code edits, waits, other work, done) with per-file line counts and tokens | [bench/TRACKER.md](bench/TRACKER.md) |
| 2. Manager | Checks those events against the task DAG and records task ownership, handoffs and shared code versions | [bench/MANAGER.md](bench/MANAGER.md) |
| 3. Recovery | The `arcade` mode: agents work in separate worktrees and share code as published versions that are verified before others pull them. Every step is checkpointed. Bad code rolls back only the agents that built on it, crashed agents resume from their last checkpoint, an agent that keeps failing hands its task to a new one, and under a checkpoint budget the most expensive unsaved work is saved first | [bench/RECOVERY.md](bench/RECOVERY.md) |

Everything runs in one benchmark harness ([bench/](bench/README.md)). It runs agents on
[TinyDB](https://github.com/msiemens/tinydb) with four tasks in a diamond DAG (A, then B and C, then D),
grades each task with a hidden test, and logs tokens, time and cost. The same harness injects controlled
faults into ARCADE and three existing systems (CAID, STORM and LogAct), so all four are measured the same way.

## Results at a glance
**Live fault injection** (Claude Sonnet 5.5; six faults plus a fault-free control per system, one seed each):

- ARCADE completed all four tasks in all six fault runs (24/24) and was the cheapest system in every run
  ($0.91 for the six fault runs, against $1.27 to $4.25 for the other systems).
- On the propagation and overwrite faults (P1, P2, W1), ARCADE cleared the fault in about 5 s and never
  broke a previously passing task.

Data and analysis: [bench/runs/faults/claude-sonnet-5-5/](bench/runs/faults/claude-sonnet-5-5/)
(`summary.csv`, [INSIGHTS.md](bench/runs/faults/claude-sonnet-5-5/INSIGHTS.md)) and
[bench/analysis.ipynb](bench/analysis.ipynb).

**Controlled recovery** (scripted agents, zero cost):

- ARCADE ends with a correct product in all six scenarios. Every alternative recovery strategy either
  leaves wrong work behind or redoes more work in at least one of them.
- After a crash, ARCADE redoes 1 to 3 steps, against 3 to 25 for restarting the crashed agent.
- The whole process was killed at 112 points across the six scenarios and resumed from disk, and every
  run finished correct.

Tables: [bench/results/](bench/results/) (`recovery_comparison.md`, `checkpoint_priority.md`,
`checkpoint_harness.md`).

## Repository layout
```text
bench/
  arcade_bench/          harness: single and four-agent runners, tracker (Part 1), manager (Part 2)
    recovery/            Part 3: the arcade mode, rollback planner, checkpoints, checkpoint scheduling
  arcade_faults/         fault injector, metrics and the cross-system comparison
  tasks/tinydb_diamond/  the four tasks (prompt, hidden test, reference patch) and the faults
  CAID/                  CAID, copied from upstream with our changes (see CAID/PROVENANCE.md)
  results/               Part 3 result tables
  runs/faults/           fault-injection runs, with summary.csv per model
  recovery_tests/        Part 3 tests (the other tests are bench/test_*.py)
  analysis.ipynb         analysis of the fault-injection results
```

## Setup Instructions

### Requirements
- Python 3.10+ and git.
- An Anthropic API key for live runs (an OpenAI key also works with `--model openai/gpt-5.5`).
  Scripted runs and tests need no key.
- Docker (Colima on macOS), only for running STORM, CAID and LogAct.

### Install
From the repo root:

```bash
bench/setup_testbed.sh             # creates .venv, installs requirements, clones TinyDB; ends with "228 passed"
cp bench/.env.example bench/.env   # then fill in ONE API key (live runs only)
```

## How to run
Run these from `bench/`. More options are in [bench/README.md](bench/README.md) and
[bench/RECOVERY.md](bench/RECOVERY.md#try-it).

**Zero-cost checks** (no API key):

```bash
../.venv/bin/python validate_tasks.py   # every hidden test and fault behaves as specified
../.venv/bin/python -m pytest -q test_tracker.py test_manager.py test_parallel.py test_faults.py
../.venv/bin/python -m pytest -q recovery_tests   # Part 3, about 12 min
```

**Agents on the testbed:**

```bash
../.venv/bin/python -m arcade_bench.run_single --task A                       # one agent, one task
../.venv/bin/python -m arcade_bench.run_parallel --mode isolated --scripted   # baselines; drop --scripted for live agents
../.venv/bin/python -m arcade_bench.run_parallel --mode shared --scripted
../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1         # ARCADE on scenario T1, about 10 s
```

**Fault-injection comparison** (live; `--fault all` runs the control first):

```bash
../.venv/bin/python -m arcade_faults.run run --system arcade --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run run --system caid   --fault all --model anthropic/claude-sonnet-5-5
../.venv/bin/python -m arcade_faults.run compare --model anthropic/claude-sonnet-5-5
```

The other systems are `storm`, `logact`, `logact-llm` and `shared`. STORM and LogAct are run from their
own checkouts at `bench/STORM-bench/STORM` and `bench/logact_bench`, which are not part of this
repository. CAID needs `uv sync` in `bench/CAID` first. See
[Fault injection](bench/README.md#fault-injection) for Docker checks and dry runs.

**Part 3 experiments** (scripted, zero cost):

```bash
../.venv/bin/python -m arcade_bench.recovery.compare_recovery   # every scenario x strategy, about 7 min
../.venv/bin/python -m arcade_bench.recovery.ckpt_sim           # checkpoint scheduling in simulation, about 15 s
../.venv/bin/python -m arcade_bench.recovery.ckpt_harness       # checkpoint scheduling in real runs, about 25 min
```

## Documentation
- [bench/README.md](bench/README.md): the harness, task set, baselines, fault injection and its metrics
- [bench/TRACKER.md](bench/TRACKER.md): Part 1, the agent tracker
- [bench/MANAGER.md](bench/MANAGER.md): Part 2, the agent manager
- [bench/RECOVERY.md](bench/RECOVERY.md): Part 3, recovery, checkpoints and checkpoint scheduling
