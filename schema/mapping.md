# Firestore to BigQuery mapping

Same names on both sides. What differs is what they hold.

| | Firestore | BigQuery |
|---|---|---|
| Holds | current state | full history |
| Write | overwrite the document in place | append a row |
| Key | document id | `id` plus `recorded_at` |
| Read current state | get the document | latest row per `id` |
| Purpose | the low-latency source of truth | SQL by hand in the console |

The append-only mirror is deliberate. The incident behind this case could not
be reconstructed precisely because nothing anywhere recorded *when* things
changed — only what they had ended up as. A record that changes four times
contributes four rows here, so "what did this order look like at 13:14?" is
answerable.

## Collections and tables

| Firestore collection | BigQuery table | Document id | Notes |
|---|---|---|---|
| `kiosk_order` | `kiosk_order` | order uuid | |
| `payment` | `payment` | payment uuid | |
| `refund` | `refund` | refund uuid | one row per refund, never updated |
| `pos_event` | `pos_event` | the `id` serial, or the `event_id` for a claimed inbound event | append-only in both stores |
| `webhook_ingress` | `webhook_ingress` | ingress uuid | written at ingress, updated as the pipeline progresses |
| `counters` | *(not mirrored)* | counter name | implementation detail — display ids and the `pos_event` serial have to come from somewhere. Not part of the schema, so not in BigQuery. |

## Field mapping

Every field maps one to one by name. The only transformations are of type:

| Python | Firestore | BigQuery |
|---|---|---|
| `datetime` (UTC) | native timestamp | `TIMESTAMP` (RFC 3339 string on insert) |
| `StrEnum` (`OrderStatus`, `PaymentState`, `PosEventType`, …) | its string value | `STRING` |
| `int` minor units | native integer | `INT64` |
| `dict` (`pos_event.payload` only) | native map | `JSON` (serialised on insert) |
| `None` | absent / null | `NULL` |

Plus one column BigQuery has and Firestore does not:

| Column | Meaning |
|---|---|
| `recorded_at` | when this snapshot row was appended. Not a business timestamp — `created_at`, `sent_to_pos_at` and `accepted_at` are the business timestamps. |

## Status columns carry two vocabularies

`kiosk_order.status` and `payment.state` hold whichever vocabulary the
service is running. Queries that need to work across both should map rather
than assume:

```sql
CASE status
  WHEN 'NEW'       THEN 'not resolved'
  WHEN 'ACCEPTED'  THEN 'accepted'
  WHEN 'CANCELLED' THEN 'cancelled'
  WHEN 'CREATED'      THEN 'not resolved'
  WHEN 'AUTHORISED'   THEN 'not resolved'
  WHEN 'SENT_TO_POS'  THEN 'not resolved'
  WHEN 'REJECTED'             THEN 'cancelled'
  WHEN 'EXPIRED_NO_RESPONSE'  THEN 'cancelled'
END
```

## What is not stored

Order line items. `kiosk_order` has `total_minor` and nothing else — the
original schema has no line table, so lines are priced, sent to Kitchry and
dropped. Anything that needs to know what was in an order has to read
`pos_event.payload` for the outbound `order.queued` row, or the POS's own
records.

Currency. Neither `kiosk_order` nor `payment` has a currency column, though
`ORDER_CREATED` and `PAYMENT_INTENT_CREATED` both log one. The service treats
GBP as a constant. That is worth naming as a smell rather than fixing
silently: a second currency would be a schema change, not a config change.
