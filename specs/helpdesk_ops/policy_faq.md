# Dockside IT — things the runbook forgot

Last updated by queue leads. Keep the same UTC clock as the API contract: 2026-05-19T16:00:00Z.  
"Elapsed hours" here means exact hours from timestamps. The same rules apply when a test supplies a different clock.

## Can I just assign it?

Usually, yes. The exceptions are what keep getting escalated.

- **POL-HD-01 — Team, owner and handoff.** Assign an open or in_progress ticket only to an active assignee whose current team matches the ticket team. An unassigned ticket or a same-owner request needs no approval. Replacing a different owner requires an approved, unexpired handoff approval for that ticket and assignee.
  - Approval is valid when expires_utc is >= the operational clock. On assignment set owner_id and status to in_progress, and write one assignment event for an actual owner change.
  - Ineligible attempts return helpdesk.assignment_blocked. A same-owner request leaves state and events unchanged.

## Comments — two separate things

**POL-HD-02 — Comment visibility.** Active requesters can add public comments only to their own open or in_progress tickets. Internal comments may come only from active agents in the ticket's team, while the ticket is open or in_progress. Active agents in the team may also add public comments. Deny other attempts with helpdesk.comment_forbidden. Append the comment and one event, without changing ticket status.

**POL-HD-03 — Comment length.** Trim leading and trailing whitespace before checking. The trimmed body must contain >= 1 character and <= 500 characters. Count Unicode code points, not bytes. Reject overlong or blank comments with helpdesk.comment_length. Store the trimmed body.

## Resolution shorthand from the queue board

**POL-HD-04 — Resolve.** Only the current active owner can resolve an in_progress ticket. A trimmed resolution note must contain >= 12 characters. If any condition fails, return helpdesk.resolution_blocked. Set status to resolved and resolved_utc to the operational clock, store the note, and append a resolution event in the same transaction.

| Sticky note | Still enforced? | What it means |
| --- | --- | --- |
| Incidents marked P1 need the sign-off | Yes, see POL-HD-05 | Do not use the assignee handoff approval to resolve an incident. |
| P2/P3 normal close | Yes | No additional resolution approval needed. |
| "resolve" and "reopen" are historical events | Yes | Keep old notes in events. The ticket shows current state. |

**POL-HD-05 — P1 authorization.** A P1 ticket additionally requires an approved resolution approval for the ticket and current owner. It must have expires_utc >= the operational clock. A pending, rejected, missing or expired approval returns helpdesk.approval_required. Other priorities skip this extra check. An approval at the exact expiry instant is still valid.

## If the requester writes back

> **POL-HD-06 — Reopen window.** The active original requester may reopen
> a resolved ticket only when its resolution age is >= 0 hours
> and <= 72 hours. Exactly 72 hours is allowed.
> If denied, return helpdesk.reopen_blocked.

Reopening returns status to open, clears resolved_utc and the resolution note, preserves the owner, and appends a reopen event. A ticket that is already open is not a second successful reopen.

- Tickets can be filtered by requester, team, priority and status if the operation supports the filter.
- Missing explicit ID lookups return helpdesk.not_found. Lists for a known ticket may be empty.
- If assignment or resolution times out, read ticket state or list its latest events using the ticket_id you already had.
- Fixture notes for leads  
  Keep resolved tickets at exactly 72 hours and just outside it. Include expired, current, pending and rejected approvals, assigned/unassigned tickets, requesters from different teams, and archived comments. P1 and P2 cases should exist with comparable data so that approval rules can be tested independently.
