# agent-env-foundry

Implementation of the Canonical Agent Environment Foundry (see `PROJECT.md`).

The implemented branch uses `EnvironmentRelease/3`: an immutable executable
actor with public tools and protected task-neutral state readback. The Direct
S2 sampler executes public actions, materializes and replays task evidence,
filters candidates through five fresh public policy runs, and publishes
checker-free TaskPacks. S3 consumes the frozen artifacts, records real tool-use
Episodes, reopens persistent state, and emits verified public training views.
The retained campaigns and claim boundaries are documented under `experiments/`.

No demo, mock, canned artifact, unit-test result, or code-shaped placeholder
constitutes a released environment or a completed live campaign. Product
intent, stage boundaries, and working rules live in `PROJECT.md`,
`DECISIONS.md`, and `AGENTS.md`.

## S2 scenario-goal joint sampling: complete Trellis task

The [existing task](.trellis/tasks/09-06-s2-task-evolution/prd.md) defines one
complete implementation on the working pipeline. Read its
[design](.trellis/tasks/09-06-s2-task-evolution/design.md),
[implementation and tests](.trellis/tasks/09-06-s2-task-evolution/implement.md),
and [pinned code audit](.trellis/tasks/09-06-s2-task-evolution/research/start-goal-code-audit.md).
The [paper-mechanism review](.trellis/tasks/09-06-s2-task-evolution/research/scenario-goal-review.md)
maps verified research to concrete guard, scenario-effect and matched-evaluation
checks within the existing scope. The curated implement/check JSONL files
include both research notes and the relevant project contracts.

The plan reuses the already implemented `reset_start` propagation instead of
rebuilding Task/S3 initialization. It adds finite legal-start discovery,
reconstruction and actual-effect checks, joint start/goal selection, three
business expansion operators, fixed-intent execution, necessary route repairs,
efficient-solver feedback, bounded recursion, deduplication, real TaskPack/S3
integration and matched-start/independent evaluation.

Evidence-triggered initialization repairs must use S1 authoring, qualification
and new immutable Release IDs. No per-task hidden setup, universal state-mapping
system, symbolic-planning platform or blanket artifact migration is required.
The plan does not claim a certified minimum-call guarantee for arbitrary tools.

The task remains **planning**. This update changes only planning material and
navigation, not runtime functionality or measured performance. The local
implementing session should validate and start this task on an implementation
instruction, then report code completion, live integration and effects
separately. Earlier broader designs are superseded, not extra checklists.

The former [plan URL](docs/plans/s2-task-evolution-implementation.md) remains
only a navigation entry to the Trellis task.
