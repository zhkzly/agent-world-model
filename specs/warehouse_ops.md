# Lake Junction Distribution — warehouse operating handbook

Domain warehouse_ops, version 1.0. The fixed clock is 2026-04-08T09:30:00Z. Quantities are integer eaches, never cases or pallets. A timeout exposes warehouse.timeout with message "Inventory operation timed out. Look up the reservation or transfer before retrying." Warehouse, SKU, reservation and transfer identifiers are strings.

## Records

- REQ-WH-01 warehouses: warehouse_id (primary key), name, region, status (active or closed).
- REQ-WH-02 skus: sku_id (primary key), sku_code (unique), name, status (active or retired).
- REQ-WH-03 stock: warehouse_id (FK warehouses), sku_id (FK skus), on_hand, reserved_qty, safety_floor. Composite primary key (warehouse_id, sku_id). Counts are nonnegative integers and reserved_qty <= on_hand.
- REQ-WH-04 reservations: reservation_id (primary key), warehouse_id and sku_id (composite FK stock), request_key, qty, status (active or released), created_utc, released_utc (nullable). (warehouse_id, request_key) is unique.
- REQ-WH-05 transfers: transfer_id (primary key), source_warehouse_id and sku_id (composite FK stock), destination_warehouse_id and sku_id (composite FK stock), request_key, qty, status (in_transit or received), sent_utc, received_utc (nullable). (source_warehouse_id, request_key) is unique.
- REQ-WH-06 movements: movement_id (primary key), warehouse_id and sku_id (composite FK stock), transfer_id (nullable FK transfers), reservation_id (nullable FK reservations), kind (reserve, release, transfer_out or transfer_in), qty, created_utc.

## Counter tools

| Tool | Input fields | Successful data |
| --- | --- | --- |
| find_skus | query string (case-insensitive code/name substring) | skus array with sku_id, sku_code, name and status, sorted by sku_code |
| get_stock | warehouse_id, sku_id | warehouse_id, sku_id, on_hand, reserved_qty, safety_floor and available_qty (max(0, on_hand - reserved_qty - safety_floor)) |
| get_reservation | warehouse_id and request_key | reservation_id, warehouse_id, sku_id, qty, status and created_utc |
| get_transfer | source_warehouse_id and request_key | transfer_id, source_warehouse_id, destination_warehouse_id, sku_id, qty, status, sent_utc and received_utc |
| list_movements | warehouse_id, optional sku_id | movements array with movement_id, kind, qty, sku_id and created_utc, most recent first |
| reserve_stock | warehouse_id, sku_id, qty (integer), request_key | reservation_id, status and qty. Changes stock, reservations, movements |
| release_reservation | reservation_id | reservation_id and status. Changes stock, reservations, movements |
| start_transfer | source_warehouse_id, destination_warehouse_id, sku_id, qty (integer), request_key | transfer_id, status and qty. Changes stock, transfers, movements |
| receive_transfer | transfer_id | transfer_id, status and qty. Changes stock, transfers, movements |

A missing record returns warehouse.not_found. Stock and movement queries include closed warehouses for historical inspection.

## Decision log

**POL-WH-01 — Reservation availability.** To reserve, the warehouse and SKU must be active. Require qty >= 1 each and qty <= on_hand minus reserved_qty minus safety_floor. A failure returns warehouse.reserve_ineligible. A new reservation increases reserved_qty and records one reserve movement.

**POL-WH-02 — Reservation identity.** For an existing (warehouse_id, request_key), repeat the original result for identical sku_id and qty, even if availability has changed or the reservation was already released. Different sku_id or qty returns warehouse.request_key_conflict. Handle replay before checking availability. Do not write another movement.

**POL-WH-03 — Reservation release.** Release requires an active reservation and age >= 0 hours and <= 24 hours measured from created_utc against the fixed or supplied clock. Return warehouse.release_ineligible otherwise, including duplicate release. Decrease reserved_qty by qty and record one release movement. An expired reservation still counts as reserved until handled outside this API.

**POL-WH-04 — Transfer dispatch.** Both warehouses must be active, distinct, and have stock records for the active SKU. Require qty >= 1 each and qty <= source on_hand minus source reserved_qty minus source safety_floor. Return warehouse.transfer_ineligible otherwise. Dispatch deducts source on_hand and records one transfer_out movement. Destination on_hand remains unchanged.

**POL-WH-05 — Transfer identity.** A retry with the same (source_warehouse_id, request_key) and identical destination_warehouse_id, sku_id and qty returns the existing transfer before eligibility checks. Any changed payload returns warehouse.request_key_conflict. One request carries one transfer_out movement.

**POL-WH-06 — Transfer receipt.** Require an in_transit transfer, an active destination, and elapsed time since sent_utc >= 30 minutes. Exactly 30 minutes is eligible. Return warehouse.receive_ineligible if too early, already received, or destination closed. Increase destination on_hand by qty, set received_utc and record one transfer_in movement atomically.

Stock fixtures should include two active and one closed warehouse, both popular and retired SKUs, a stock position exactly at its safety floor, quantities where consuming the last available each is legal, reservations on either side of exactly 24 hours, and dispatches both 29 and 30 minutes before the default clock.
