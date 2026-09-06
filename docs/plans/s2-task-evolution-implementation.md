# S2 scenario-goal task evolution — Trellis entry

The maintained plan is `.trellis/tasks/09-06-s2-task-evolution`:

- [Requirements and acceptance](../../.trellis/tasks/09-06-s2-task-evolution/prd.md)
- [Scenario-goal joint sampling design](../../.trellis/tasks/09-06-s2-task-evolution/design.md)
- [Implementation and test plan](../../.trellis/tasks/09-06-s2-task-evolution/implement.md)
- [Pinned start-handling code audit](../../.trellis/tasks/09-06-s2-task-evolution/research/start-goal-code-audit.md)
- [Task metadata](../../.trellis/tasks/09-06-s2-task-evolution/task.json)

The plan now explicitly reuses the existing reset_start chain, adds a finite
inventory and actual-effect checks for legal initial scenarios, and jointly
selects a start with the task goal. Three expansion operators, efficient-solver
feedback, bounded recursion, official TaskPack/S3 integration and independent
comparisons remain in the complete delivery.

No universal planner/state mapper or blanket format migration is required.
Only demonstrated initialization gaps justify bounded S1 authoring repairs and
new qualified Releases. A changed start or a longer witness is not a certified
minimum-call guarantee.

This is a navigation stub, not a second specification. Earlier scopes survive
only in Git history. The task remains planning; this update does not activate
implementation, alter runtime code or claim native campaign results.
