# North Quay Market — order operations

Domain order_ops, version 1.0. This service gives fulfillment and customer-care staff one view of orders, parcel labels and partial refunds. All money is integer USD cents. All timestamps are ISO 8601 UTC. Use 2026-03-12T12:00:00Z as the default operational clock. An inconclusive RPC returns orders.timeout with message "Order operation timed out. Check order state before retrying." Identifiers are strings.

## Data contracts

- REQ-ORD-01 customers: customer_id (primary key), display_name, email, account_status (active or suspended).
- REQ-ORD-02 orders: order_id (primary key), customer_id (FK customers), status (paid, shipped, delivered, canceled), placed_utc, delivered_utc (nullable), currency (USD), charged_cents, cancellation_reason (nullable).
- REQ-ORD-03 order_items: item_id (primary key), order_id (FK orders), sku, ordered_qty, unit_price_cents. ordered_qty is positive.
- REQ-ORD-04 shipments: shipment_id (primary key), order_id (FK orders, one shipment per order), tracking_code (unique), carrier, status (in_transit or delivered), shipped_utc, delivered_utc (nullable).
- REQ-ORD-05 refunds: refund_id (primary key), order_id (FK orders), request_key, reason (damaged or changed_mind), total_cents, created_utc. (order_id, request_key) is unique.
- REQ-ORD-06 refund_items: refund_item_id (primary key), refund_id (FK refunds), item_id (FK order_items), quantity, amount_cents. Use one line per item in each refund.

## Tools

Read tools do not modify state. Missing exact lookups return orders.not_found. Lists return an empty array when a valid parent has no matching children.

| Tool | Parameters | Successful data |
| --- | --- | --- |
| find_orders | customer_id, optional status | orders array with order_id, status, placed_utc and charged_cents, most recent first |
| get_order | order_id | order_id, customer_id, status, placed_utc, delivered_utc, charged_cents and items with item_id, sku, ordered_qty and unit_price_cents |
| list_shipments | order_id | shipments array with shipment_id, tracking_code, carrier, status, shipped_utc and delivered_utc |
| list_refunds | order_id | refunds array with refund_id, request_key, reason, total_cents and created_utc |
| get_refund_by_key | order_id, request_key | refund_id, order_id, request_key, reason, total_cents and lines with item_id, quantity and amount_cents |
| cancel_order | order_id, reason (nonblank string) | order_id and status. Changes orders only |
| create_shipment | order_id, carrier, tracking_code | shipment_id, tracking_code and order status. Changes orders and shipments |
| mark_delivered | shipment_id | shipment_id, order_id, status and delivered_utc. Changes orders and shipments in one transaction |
| issue_refund | order_id, item_id, quantity (integer), reason, request_key | refund_id, request_key, total_cents. Changes refunds and refund_items |

## Operations policy

**POL-ORD-01 — Paid-order cancellation.** A paid order with no shipment may be canceled only when its age is >= 0 hours and <= 2 hours. Exactly two hours is eligible. A canceled, shipped or delivered order, a future order, or an older order returns orders.cancel_ineligible. Record the reason and leave all item quantities unchanged.

**POL-ORD-02 — Shipment creation.** Only a paid order belonging to an active customer may be shipped. Require a carrier and unique tracking code. An existing shipment, duplicate tracking code, suspended customer, or any order state other than paid returns orders.ship_ineligible. Creation sets the shipment to in_transit and the order to shipped at the same commit.

**POL-ORD-03 — Delivery transition.** A delivery can be recorded only when the shipment is in_transit, its order is shipped, and elapsed time since shipped_utc is >= 0 minutes. A duplicate delivery or a clock before shipment returns orders.delivery_ineligible. Set both delivered_utc values to the operational clock and both states to delivered.

**POL-ORD-04 — Refund window.** A delivered order is eligible when refund age since delivered_utc is >= 0 days and <= 30 days. Measure exact elapsed UTC time with no date rounding. Other order states, a missing delivered_utc, a future delivery or a later request return orders.refund_window.

**POL-ORD-05 — Partial refund quantity.** The item must belong to the order. The quantity must be >= 1 unit and <= the item’s ordered quantity minus all quantities previously refunded for that item. Return orders.refund_quantity for a mismatched item or quantity outside the limit. The amount is quantity times unit_price_cents with no rounding.

**POL-ORD-06 — Refund request identity.** A request_key is scoped to an order. A replay with the same item_id, quantity and reason returns the existing refund before rechecking age or remaining quantity. A replay with any of those fields changed returns orders.refund_key_conflict. A new key creates both records atomically and can be looked up by order_id and request_key after a timeout.

For fixture data include active and suspended customers, orders exactly 2 hours and just over 2 hours old, orders delivered exactly 30 days and just over 30 days ago, in-transit and delivered shipments, and a delivered order with both a still-refundable item and a fully refunded item. Include matching child rows and enough unaffected orders for realistic searches.
