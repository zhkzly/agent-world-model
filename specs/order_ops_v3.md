# North Quay Market — Order Operations V3 (Multi-Channel Support & Fulfillment)

Domain `order_ops_v3`, version `1.0`. This service powers fulfillment and customer-care specialists handling order inspection, shipment tracking, partial refunds, customer escalation notes, and workspace return/inbox documents. All money is integer USD cents. All timestamps are ISO 8601 UTC. Use `2026-03-12T12:00:00Z` as the default operational clock. An inconclusive RPC returns `orders.timeout` with message `"Order operation timed out. Check order state before retrying."`. Identifiers are strings.

Workspace documents live under two deterministic folders inside `seed_workspace` / episode workspace:
- `inbox/` — customer email/message JSON files (`inbox/*.json`) referencing customer email/name, office location, or refund complaints.
- `returns/` — return inspection and resolution markdown notes (`returns/*.md`).

## Data contracts

- **REQ-ORD-01 `customers`**: `customer_id` (primary key; natural_keys: `display_name`, `email`), `display_name`, `email`, `office`, `account_status` (`active` or `suspended`), `notes` (string).
- **REQ-ORD-02 `orders`**: `order_id` (primary key; natural_keys: `placed_utc`, `shipping_office`), `customer_id` (FK `customers`), `status` (`paid`, `shipped`, `delivered`, `canceled`), `shipping_office`, `placed_utc`, `delivered_utc` (nullable), `currency` (`USD`), `charged_cents`, `cancellation_reason` (nullable).
- **REQ-ORD-03 `order_items`**: `item_id` (primary key; natural_keys: `sku`, `title`), `order_id` (FK `orders`), `sku`, `title`, `ordered_qty`, `unit_price_cents`. `ordered_qty` is positive.
- **REQ-ORD-04 `shipments`**: `shipment_id` (primary key; natural_keys: `tracking_code`), `order_id` (FK `orders`, one shipment per order), `tracking_code` (unique), `carrier`, `status` (`in_transit` or `delivered`), `shipped_utc`, `delivered_utc` (nullable).
- **REQ-ORD-05 `refunds`**: `refund_id` (primary key; natural_keys: `request_key`), `order_id` (FK `orders`), `request_key`, `reason` (`damaged` or `changed_mind`), `total_cents`, `created_utc`. `(order_id, request_key)` is unique.
- **REQ-ORD-06 `refund_items`**: `refund_item_id` (primary key), `refund_id` (FK `refunds`), `item_id` (FK `order_items`), `quantity`, `amount_cents`. Use one line per item in each refund.

## Tools

Read tools never mutate SQLite or workspace files. Missing exact lookups return `orders.not_found`. Paginated list/search tools cap `limit` at `10` (default `10`, valid `1..10`) and return an empty list when no records match. Tool `input_schema.examples` must use synthetic placeholder strings (never real seeded IDs).

| Tool | Parameters | Successful data |
| --- | --- | --- |
| `search_customers` | `query` (string), optional `limit` (integer 1..10) | `customers` array (`customer_id`, `display_name`, `email`, `office`, `account_status`) matching substring in `display_name` or `email` |
| `get_customer` | `customer_id` | `customer_id`, `display_name`, `email`, `office`, `account_status`, `notes` |
| `find_orders` | `customer_id`, optional `status`, optional `placed_after`, optional `placed_before`, optional `limit` (1..10) | `orders` array (`order_id`, `status`, `shipping_office`, `placed_utc`, `delivered_utc`, `charged_cents`), most recent first |
| `get_order` | `order_id` | `order_id`, `customer_id`, `status`, `shipping_office`, `placed_utc`, `delivered_utc`, `charged_cents`, `items` (`item_id`, `sku`, `title`, `ordered_qty`, `unit_price_cents`) |
| `list_shipments` | `order_id` | `shipments` array (`shipment_id`, `tracking_code`, `carrier`, `status`, `shipped_utc`, `delivered_utc`) |
| `list_refunds` | `order_id` | `refunds` array (`refund_id`, `request_key`, `reason`, `total_cents`, `created_utc`) |
| `get_refund_by_key` | `order_id`, `request_key` | `refund_id`, `order_id`, `request_key`, `reason`, `total_cents`, `lines` (`item_id`, `quantity`, `amount_cents`) |
| `list_workspace_docs` | optional `folder` (`inbox` or `returns`), optional `query` (string), optional `limit` (1..10) | `docs` array (`path`, `folder`, `preview`) matching optional folder and filename/content substring |
| `read_workspace_doc` | `path` (relative workspace path, e.g. `returns/...` or `inbox/...`) | `path`, `content` (exact text content). Missing or `..` traversal returns `orders.not_found` |
| `cancel_order` | `order_id`, `reason` (nonblank string) | `order_id`, `status`. Changes `orders` only |
| `create_shipment` | `order_id`, `carrier`, `tracking_code` (nonblank) | `shipment_id`, `tracking_code`, `order_status`. Changes `orders` and `shipments` |
| `mark_delivered` | `shipment_id` | `shipment_id`, `order_id`, `status`, `delivered_utc`. Changes `orders` and `shipments` atomically |
| `issue_refund` | `order_id`, `item_id`, `quantity` (integer), `reason` (`damaged` or `changed_mind`), `request_key` (nonblank) | `refund_id`, `request_key`, `total_cents`. Changes `refunds` and `refund_items` |
| `write_return_note` | `path` (must start with `returns/` and end `.md`, no `..`), `content` (nonblank string) | `path`, `bytes_written`. Mutates workspace `returns/` only (no SQLite changes); invalid paths or blank content return `orders.invalid_note` |
| `update_customer_note` | `customer_id`, `note` (nonblank string) | `customer_id`, `notes`. Changes `customers` (`notes`) only; missing customer returns `orders.not_found` |

## Operations policy

- **POL-ORD-01 — Paid-order cancellation.** A `paid` order with no shipment may be canceled only when age (`clock_utc - placed_utc`) is `>= 0` hours and `<= 2` hours (inclusive of `2.0` hours). Canceled, shipped, delivered, future, or older orders return `orders.cancel_ineligible`. Record `cancellation_reason` and leave item quantities unchanged.
- **POL-ORD-02 — Shipment creation.** Only a `paid` order belonging to an `active` customer may be shipped. Require nonblank `carrier` and unique nonblank `tracking_code`. Existing shipment, duplicate tracking code, `suspended` customer, or non-`paid` status returns `orders.ship_ineligible`. Sets shipment to `in_transit` and order to `shipped` atomically.
- **POL-ORD-03 — Delivery transition.** Only an `in_transit` shipment on a `shipped` order with `clock_utc - shipped_utc >= 0` minutes may be marked delivered. Duplicate delivery or clock before `shipped_utc` returns `orders.delivery_ineligible`. Sets both `delivered_utc` values to `clock_utc` and both states to `delivered`.
- **POL-ORD-04 — Refund window.** A `delivered` order is eligible when `clock_utc - delivered_utc` is `>= 0` days and `<= 30` days (exact UTC elapsed seconds, no date rounding). Other statuses, missing `delivered_utc`, future delivery, or age `> 30` days return `orders.refund_window`.
- **POL-ORD-05 — Partial refund quantity.** `item_id` must belong to `order_id`. `quantity` must be `>= 1` and `<= ordered_qty - sum(prior refunded quantity for item_id)`. Violations return `orders.refund_quantity`. `amount_cents = quantity * unit_price_cents`.
- **POL-ORD-06 — Refund request identity.** `(order_id, request_key)` is scoped per order. Identical replay (`item_id`, `quantity`, `reason`) returns the existing refund without rechecking age or remaining quantity. Conflicting replay returns `orders.refund_key_conflict`. New key creates `refunds` + `refund_items` atomically and is readable via `get_refund_by_key` after timeout.
- **POL-ORD-07 — Verified return note & escalation logging.** Return notes written via `write_return_note` must target existing or new `returns/<name>.md` files (reject `inbox/` writes or traversal with `orders.invalid_note`), and `update_customer_note` requires an existing customer and nonblank note (returns `orders.invalid_note` on blank note).

## Seed data & workspace fixture requirements

Generate `>= 180` deterministic SQLite rows across the 6 tables AND `>= 15` deterministic workspace documents (`inbox/*.json` and `returns/*.md`), including:
1. At least **two distinct customers named `"Maya Chen"`** (one `active` with email `maya.chen.north@example.com` and office `"North Quay"`, one `active` with email `maya.chen.harbor@example.com` and office `"Harbor Annex"`), plus additional distinct customers (including same-surname distractors and `suspended` accounts) totaling `>= 20` customers.
2. Each Maya Chen and several other customers have **multiple orders** (`>= 2` orders per customer across statuses `paid`, `shipped`, `delivered`, `canceled`), including delivered orders with **mixed items** (e.g., 1 damaged eligible item + 1 already-fully-refunded item), orders at exact `2h` and `30d` boundaries vs just outside (`2h+1s`, `30d+1s`), and in-transit vs delivered shipments.
3. Matching workspace documents (`inbox/*.json`, `returns/*.md`) mentioning customer names/emails/offices, SKU names (`Mechanical Keyboard`, `USB-C Hub`, etc.), and return inspection notes linked to real seeded scenarios without embedding raw SQLite primary keys in ambiguous-free-only ways (use natural clues: customer name, email, office, delivery date, SKU title).
