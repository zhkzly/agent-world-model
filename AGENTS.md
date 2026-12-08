<!-- MAINLINE-WORKFLOW:START -->
## Mainline Alignment (Lightweight Anti-Drift)

- **Anchors**: Constraint = `CHARTER.md`, Mainline = `MILESTONES.md`.
- **Discussion is not execution**: On exploratory or design-only turns, edit zero files and plans; end with 1–2 plain lines in the user's language noting no files/plans were changed, naming the bound mainline doc (or current focus), and stating that confirmed changes will be synced before editing.
- **Intent precedence**: The latest explicit user intent outranks any stale active task or injected workflow phase.
- **Re-anchor after reset/compaction**: At the start of a new session or after context compaction, re-read both bound anchors before editing work files.
- **No silent waivers or parallel plans**: Before changing scope/principles, closing/cancelling a task, or pivoting mid-way, use the `mainline-workflow` skill to update the bound anchor in place; speak to the user in plain language and cite constraint IDs only when a conflict or waiver occurs.
- **Aggressive clean-break refactoring (zero baggage)**: The user encourages bold, direct clean-break iterations to simplify and improve code in one pass — delete obsolete modules, premature abstractions, and historical baggage outright without leaving compatibility shims (`C-10`/`NO-09`), keeping only frozen `benchmarks/clinic_ops/` (`C-02`) untouched.
<!-- MAINLINE-WORKFLOW:END -->
