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

## S2 execution-feedback task synthesis: complete Trellis plan

The [existing task PRD](.trellis/tasks/09-06-s2-task-evolution/prd.md),
[technical design](.trellis/tasks/09-06-s2-task-evolution/design.md), and
[detailed execution plan](.trellis/tasks/09-06-s2-task-evolution/implement.md)
define one complete implementation deliverable on `s3-sft-trajectories`.
The task includes explicit code integration steps, T01–T48 behavior tests,
real TaskPack/S3 validation and completion evidence. W0–W7 are internal
dependency checkpoints, not separate product releases.

The plan combines checked start-goal sampling, three bounded expansion modes,
fixed-intent execution, necessary route-verification repairs, efficient-solver
and completion-progress audits, explicit corpus selection, finite feedback
search and the existing official S3/cold-read path. It preserves S1 publication:
a task being short or a complexity audit being inconclusive cannot block
Release or start an endless Builder repair loop.

The [evaluation protocol](.trellis/tasks/09-06-s2-task-evolution/research/evaluation-protocol.md)
requires same-filter, cost-controlled strong baselines, independent probes,
blinded audit records and honest recruitment/research evidence. The
[code integration audit](.trellis/tasks/09-06-s2-task-evolution/research/implementation-code-audit.md)
documents concrete API gaps. The
[config template](.trellis/tasks/09-06-s2-task-evolution/config.example.json)
is planning-only and intentionally not a runnable configuration until actual
paths and routes are resolved.

Status is **planning**, not implemented functionality or measured improvement.
No task activation, worker dispatch, runtime contract change or live campaign
is performed by this documentation commit. Current planning files supersede
conflicting earlier designs; historical research is not another checklist.
The [former plan path](docs/plans/s2-task-evolution-implementation.md) remains
navigation only.
