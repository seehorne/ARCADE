# ARCADE
ARCADE: Agent Recovery and Checkpointing Across Dependent Executions. CSE585 F'26

## Authors
Ruiqi Chen [(ruiqich)](mailto:ruiqich@umich.edu), Michela Marchini [(mchini)](mailto:mchini@umich.edu), Marilyn Rego [(mrego)](mailto:mrego@umich.edu), Ellie Seehorn [(seehorn)](mailto:seehorn@umich.edu)

## Overview
TODO: overview of project

The Part 2 agent manager/controller is implemented in the benchmark harness.
Its architecture, Part 1 event contract, task-transfer protocol, and Part 3
snapshot contract are documented in [bench/MANAGER.md](bench/MANAGER.md).

Part 3 (recovery) adds an `arcade` mode to the harness. Agents share code as
published versions, every step is checkpointed, bad code rolls back only the agents
that built on it, and crashed agents resume from their last checkpoint. What it
does, what is finished, and how to try it: [bench/RECOVERY.md](bench/RECOVERY.md).

## Setup Instructions
TODO: how to set up

### Requirements
TODO: stuff outside our project needed for this

## How to run
TODO: run instructions

Benchmark harness: see [bench/README.md](bench/README.md).
