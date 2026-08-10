-- Example analytical queries for the `five` dataset.
--
-- The tables are append-only snapshot histories, so nearly every query starts
-- by reducing to the latest row per id. `latest_order` and `latest_payment`
-- below are that reduction, repeated in each query so any one of them can be
-- pasted into the BigQuery console on its own.
--
-- Note the text joins: payment.order_ref holds a display_id, not a key. That
-- is how the original schema has it.

-- =====================================================================
-- 1. Orders charged but never accepted, and what they are worth.
--
--    This is the ORD-8842 query. Under LEGACY_FLOW it returns rows; in the
--    corrected flow it should return nothing, because nothing is captured
--    before an acceptance. Run it as a monitor, not as a report: every row
--    is a customer holding a receipt for food nobody agreed to make.
-- =====================================================================
WITH latest_order AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.kiosk_order`
  ) WHERE rn = 1
),
latest_payment AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.payment`
  ) WHERE rn = 1
)
SELECT
  o.display_id,
  o.merchant_id,
  o.channel_id,
  o.status                                                       AS order_status,
  p.state                                                        AS payment_state,
  o.total_minor,
  o.created_at,
  o.sent_to_pos_at,
  TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), o.created_at, MINUTE)      AS minutes_since_created
FROM latest_order AS o
JOIN latest_payment AS p
  ON p.order_ref = o.display_id
WHERE p.state IN ('SUCCEEDED', 'CAPTURED')      -- both vocabularies
  AND o.status NOT IN ('ACCEPTED')
ORDER BY o.created_at;

-- Total exposure, one number, for the same population.
WITH latest_order AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.kiosk_order`
  ) WHERE rn = 1
),
latest_payment AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.payment`
  ) WHERE rn = 1
)
SELECT
  COUNT(*)                            AS orders_charged_but_not_accepted,
  SUM(o.total_minor)                  AS total_minor,
  ROUND(SUM(o.total_minor) / 100, 2)  AS total_major
FROM latest_order AS o
JOIN latest_payment AS p
  ON p.order_ref = o.display_id
WHERE p.state IN ('SUCCEEDED', 'CAPTURED')
  AND o.status NOT IN ('ACCEPTED');

-- =====================================================================
-- 2. Distribution of the time between sent_to_pos_at and acceptance.
--
--    This is how the acceptance deadline gets chosen. Set
--    ACCEPT_DEADLINE_SECONDS above p99 or expect LATE_POS_ACCEPT warnings
--    and customers voided while the kitchen was making their food.
--
--    It cannot be run against legacy data: sent_to_pos_at does not exist
--    there, and created_at is when the row was written, not when the POS
--    received the order. That gap is the reason for the column.
-- =====================================================================
WITH latest_order AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.kiosk_order`
  ) WHERE rn = 1
),
accepted AS (
  SELECT
    merchant_id,
    TIMESTAMP_DIFF(accepted_at, sent_to_pos_at, SECOND) AS accept_seconds
  FROM latest_order
  WHERE status = 'ACCEPTED'
    AND sent_to_pos_at IS NOT NULL
    AND accepted_at   IS NOT NULL
)
SELECT
  merchant_id,
  COUNT(*)                                          AS accepted_orders,
  ROUND(AVG(accept_seconds), 1)                     AS mean_seconds,
  APPROX_QUANTILES(accept_seconds, 100)[OFFSET(50)] AS p50_seconds,
  APPROX_QUANTILES(accept_seconds, 100)[OFFSET(90)] AS p90_seconds,
  APPROX_QUANTILES(accept_seconds, 100)[OFFSET(99)] AS p99_seconds,
  MAX(accept_seconds)                               AS max_seconds
FROM accepted
GROUP BY merchant_id
ORDER BY p99_seconds DESC;

-- The same data as a histogram, in 15-second buckets.
WITH latest_order AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.kiosk_order`
  ) WHERE rn = 1
)
SELECT
  DIV(TIMESTAMP_DIFF(accepted_at, sent_to_pos_at, SECOND), 15) * 15 AS bucket_start_seconds,
  COUNT(*) AS orders
FROM latest_order
WHERE status = 'ACCEPTED' AND sent_to_pos_at IS NOT NULL AND accepted_at IS NOT NULL
GROUP BY bucket_start_seconds
ORDER BY bucket_start_seconds;

-- =====================================================================
-- 3. Webhooks received whose signature failed.
--
--    A steady trickle usually means a secret rotated on one side only. A
--    burst from an unfamiliar source_ip means something else entirely.
-- =====================================================================
WITH latest_ingress AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.webhook_ingress`
  ) WHERE rn = 1
)
SELECT
  received_at,
  source_ip,
  raw_external_id,
  event_type,
  match_result
FROM latest_ingress
WHERE signature_result = 'invalid'
ORDER BY received_at DESC
LIMIT 200;

-- Failed signatures per hour and source, for spotting a rotation.
WITH latest_ingress AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.webhook_ingress`
  ) WHERE rn = 1
)
SELECT
  TIMESTAMP_TRUNC(received_at, HOUR)        AS hour,
  source_ip,
  COUNTIF(signature_result = 'invalid')     AS invalid,
  COUNTIF(signature_result = 'valid')       AS valid
FROM latest_ingress
WHERE signature_result != 'pending'
GROUP BY hour, source_ip
HAVING invalid > 0
ORDER BY hour DESC;

-- =====================================================================
-- 4. Webhooks discarded by the 30 minute matching window.
--
--    Every row is a legitimate POS message that was thrown away. This is
--    the query that would have found the 34-minute acceptance.
-- =====================================================================
WITH latest_ingress AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.webhook_ingress`
  ) WHERE rn = 1
),
latest_order AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.kiosk_order`
  ) WHERE rn = 1
)
SELECT
  i.received_at,
  i.raw_external_id,
  i.event_type,
  o.status                                                  AS order_status,
  o.created_at,
  TIMESTAMP_DIFF(i.received_at, o.created_at, MINUTE)       AS minutes_after_created
FROM latest_ingress AS i
LEFT JOIN latest_order AS o
  ON o.display_id = i.raw_external_id
WHERE i.signature_result = 'valid'
  AND i.match_result = 'unmatched'
ORDER BY i.received_at DESC;

-- =====================================================================
-- 5. Late acceptances: the deadline is too short.
--
--    An acceptance whose event arrived after the order was already expired.
--    Every row is a customer voided while the kitchen was cooking.
-- =====================================================================
WITH latest_order AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.kiosk_order`
  ) WHERE rn = 1
)
SELECT
  e.order_display_id,
  o.status                                                    AS final_status,
  o.resolution_reason,
  o.sent_to_pos_at,
  o.resolved_at,
  e.received_at                                               AS accept_received_at,
  TIMESTAMP_DIFF(e.received_at, o.sent_to_pos_at, SECOND)     AS accept_seconds,
  TIMESTAMP_DIFF(e.received_at, o.resolved_at, SECOND)        AS seconds_late
FROM `five-505015.five.pos_event` AS e
JOIN latest_order AS o
  ON o.display_id = e.order_display_id
WHERE e.event_type = 'order.accepted'
  AND JSON_VALUE(e.payload, '$.action') = 'no_change'
ORDER BY seconds_late DESC;

-- =====================================================================
-- 6. Duplicate refunds: more than one refund row for a single payment.
--
--    The exposure a replayed order.rejected opens when webhooks have no
--    event id. Should always be empty.
-- =====================================================================
WITH latest_refund AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.refund`
  ) WHERE rn = 1
),
latest_payment AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.payment`
  ) WHERE rn = 1
)
SELECT
  p.order_ref                    AS display_id,
  r.payment_id,
  COUNT(*)                       AS refund_rows,
  SUM(r.amount_minor)            AS refunded_minor,
  ANY_VALUE(p.amount_minor)      AS charged_minor
FROM latest_refund AS r
JOIN latest_payment AS p ON p.id = r.payment_id
GROUP BY display_id, r.payment_id
HAVING refund_rows > 1
ORDER BY refunded_minor DESC;

-- =====================================================================
-- 7. Duplicate kitchen orders: the same external_id queued more than once.
--
--    What a retry without an idempotency key produces. The kitchen made it
--    twice; the customer paid once.
-- =====================================================================
SELECT
  order_display_id,
  COUNT(*)                                      AS queued_rows,
  ARRAY_AGG(JSON_VALUE(payload, '$.vendor_ref') ORDER BY received_at) AS vendor_refs,
  MIN(received_at)                              AS first_queued_at,
  MAX(received_at)                              AS last_queued_at
FROM `five-505015.five.pos_event`
WHERE event_type = 'order.queued'
  AND JSON_VALUE(payload, '$.reason') IS NULL   -- exclude the expiry marker rows
GROUP BY order_display_id
HAVING queued_rows > 1
ORDER BY queued_rows DESC;

-- =====================================================================
-- 8. Outcome mix per merchant, and the daily rollup discrepancy.
--
--    `paid` exceeding `accepted + cancelled` is the 241/236/3/239 line from
--    the original log: orders charged and never resolved either way.
-- =====================================================================
WITH latest_order AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.kiosk_order`
  ) WHERE rn = 1
),
latest_payment AS (
  SELECT * EXCEPT (rn) FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY recorded_at DESC) AS rn
    FROM `five-505015.five.payment`
  ) WHERE rn = 1
)
SELECT
  o.merchant_id                                                        AS merchant,
  DATE(o.created_at)                                                   AS day,
  COUNT(*)                                                             AS orders,
  COUNTIF(o.status = 'ACCEPTED')                                       AS accepted,
  COUNTIF(o.status IN ('CANCELLED', 'REJECTED', 'EXPIRED_NO_RESPONSE')) AS cancelled,
  COUNTIF(p.state IN ('SUCCEEDED', 'CAPTURED', 'REFUNDED'))            AS paid,
  COUNTIF(p.state IN ('SUCCEEDED', 'CAPTURED', 'REFUNDED'))
    - COUNTIF(o.status = 'ACCEPTED')
    - COUNTIF(o.status IN ('CANCELLED', 'REJECTED', 'EXPIRED_NO_RESPONSE')) AS unaccounted
FROM latest_order AS o
LEFT JOIN latest_payment AS p
  ON p.order_ref = o.display_id
GROUP BY merchant, day
ORDER BY unaccounted DESC, day DESC;
