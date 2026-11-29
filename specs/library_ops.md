# Library Operations (`library_ops`) — PRD & Operational Policy

**Domain ID**: `library_ops`  
**Version**: `1.0`  
**Reference Clock (UTC)**: `2026-07-10T14:00:00Z`  
**Units**: `fine_cents: cents`, `loan_window_days: days`, `hold_expiry_hours: hours`  
**RPC Timeout**: code `library.rpc_timeout`, message `"Library service outcome unknown"`

## 1. Data Entities

- `REQ-LIB-01` Table `branches` (`branch_id` PK): columns `branch_id`, `name`, `status` (`active` or `closed`). Tracks library branches.
- `REQ-LIB-02` Table `members` (`member_id` PK): columns `member_id`, `full_name`, `home_branch_id` (FK -> `branches.branch_id`), `status` (`active` or `suspended`), `unpaid_fines_cents` (integer >= 0), `max_active_loans` (integer >= 1).
- `REQ-LIB-03` Table `copies` (`copy_id` PK): columns `copy_id`, `isbn`, `title`, `branch_id` (FK -> `branches.branch_id`), `condition` (`good`, `damaged`, `lost`), `status` (`available`, `checked_out`, `on_hold`).
- `REQ-LIB-04` Table `loans` (`loan_id` PK): columns `loan_id`, `copy_id` (FK -> `copies.copy_id`), `member_id` (FK -> `members.member_id`), `checkout_utc`, `due_utc`, `returned_utc` (nullable), `status` (`active`, `returned`).
- `REQ-LIB-05` Table `holds` (`hold_id` PK): columns `hold_id`, `copy_id` (FK -> `copies.copy_id`), `member_id` (FK -> `members.member_id`), `placed_utc`, `expires_utc`, `status` (`active`, `fulfilled`, `cancelled`).

## 2. Operational Policies

- `POL-LIB-01` **Checkout Eligibility**: A copy may be checked out via `checkout_copy` only when the member's `status` is `active`, `unpaid_fines_cents <= 1000`, the member's current count of `active` loans is strictly `< max_active_loans`, the copy's `status` is `available`, its `condition` is `good`, and its branch `status` is `active`. Otherwise reject with `library.checkout_blocked`.
- `POL-LIB-02` **Loan Return & Overdue Fine**: Returning a loan via `return_copy` requires the loan `status` to be `active` and `checkout_utc <= clock_utc` (otherwise reject with `library.return_blocked`). Returning sets loan `status` to `returned`, `returned_utc` to `clock_utc`, copy `status` to `available`, and if `clock_utc > due_utc` adds `200` cents per full or partial overdue day (at least `200` cents whenever `clock_utc > due_utc`) to the member's `unpaid_fines_cents`.
- `POL-LIB-03` **Hold Placement**: Placing a hold via `place_hold` requires an `active` member with `unpaid_fines_cents <= 1000`, a copy with `status` equal to `available` and `condition` equal to `good`, and an `active` copy branch; otherwise reject with `library.hold_blocked`. Placing a hold sets copy `status` to `on_hold` and creates an `active` hold with `placed_utc = clock_utc` and `expires_utc = clock_utc + 48 hours`.
- `POL-LIB-04` **Hold Cancellation Window**: Cancelling a hold via `cancel_hold` requires the hold `status` to be `active` and elapsed hours since `placed_utc` between `0` and `48` inclusive (`0 <= age_hours <= 48` relative to `clock_utc`, i.e. `clock_utc >= placed_utc` and `clock_utc <= expires_utc`). Otherwise reject with `library.cancel_hold_blocked`. Cancellation sets hold `status` to `cancelled` and copy `status` to `available`.
- `POL-LIB-05` **Fine Payment**: Recording a payment via `pay_fine` requires an `active` or `suspended` member with `unpaid_fines_cents >= amount_cents` and `amount_cents >= 100`; otherwise reject with `library.payment_blocked`. Payment deducts `amount_cents` from `members.unpaid_fines_cents`.

## 3. Tool Catalog

### Read Tools (Never Mutate State)
1. `get_member(member_id)` -> returns member record (`member_id`, `full_name`, `home_branch_id`, `status`, `unpaid_fines_cents`, `max_active_loans`, plus `active_loan_count`) or `library.not_found`.
2. `find_copies(isbn?, branch_id?, status?)` -> returns `{"copies": [...]}` matching provided filters.
3. `get_copy(copy_id)` -> returns copy record plus its branch `status` as `branch_status`, or `library.not_found`.
4. `list_loans(member_id?, copy_id?, status?)` -> returns `{"loans": [...]}` matching filters.
5. `get_hold(hold_id)` -> returns hold record or `library.not_found`.

### Write Tools (Transactional SQLite Mutations)
6. `checkout_copy(copy_id, member_id, loan_days)` (`mutates_tables: ["loans", "copies"]`, policies: `["POL-LIB-01"]`): `loan_days` integer in `1..14`. Creates a new `active` loan with `checkout_utc = clock_utc`, `due_utc = clock_utc + loan_days days`, sets copy `status = 'checked_out'`, returns loan record.
7. `return_copy(loan_id)` (`mutates_tables: ["loans", "copies", "members"]`, policies: `["POL-LIB-02"]`): returns updated loan + `fine_added_cents` + `member_unpaid_fines_cents`.
8. `place_hold(copy_id, member_id)` (`mutates_tables: ["holds", "copies"]`, policies: `["POL-LIB-03"]`): creates `active` hold, sets copy `status = 'on_hold'`, returns hold record.
9. `cancel_hold(hold_id)` (`mutates_tables: ["holds", "copies"]`, policies: `["POL-LIB-04"]`): cancels hold, sets copy `status = 'available'`, returns hold record.
10. `pay_fine(member_id, amount_cents)` (`mutates_tables: ["members"]`, policies: `["POL-LIB-05"]`): deducts `amount_cents`, returns updated member record.
