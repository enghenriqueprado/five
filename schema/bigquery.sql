-- BigQuery DDL for the `five` dataset, project five-505015.
--
-- These tables mirror the Firestore collections and carry the same names as
-- the original schema: kiosk_order, payment, refund, pos_event, plus the new
-- webhook_ingress. Column names are the original column names, including the
-- awkward ones — payment.order_ref and pos_event.order_display_id both hold a
-- display_id as text with no key relationship to kiosk_order.id.
--
-- Firestore holds current state and is overwritten in place. BigQuery is
-- append-only and holds history: every state change writes a new row with the
-- same id plus a recorded_at, and current state is the latest row per id.
-- That difference is the point. The incident behind this case could not be
-- reconstructed precisely because nothing recorded when things changed.
--
-- Flat columns only. No nested or repeated fields, and one JSON column —
-- pos_event.payload — which is JSON in the original too.
-- Money is INT64 minor units. Timestamps are TIMESTAMP.
--
-- Run this once in the BigQuery console.

CREATE SCHEMA IF NOT EXISTS `five-505015.five`
OPTIONS (location = 'europe-west2');

-- ---------------------------------------------------------------------
-- kiosk_order
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `five-505015.five.kiosk_order` (
  -- original columns
  id                STRING    NOT NULL,   -- uuid
  display_id        STRING    NOT NULL,   -- ORD-8842
  channel_id        STRING,               -- the device id, e.g. kiosk-cmdn-01
  merchant_id       STRING,               -- 4f2a-camden
  created_at        TIMESTAMP,
  accepted_at       TIMESTAMP,
  status            STRING,               -- legacy: NEW | ACCEPTED | CANCELLED
                                          -- corrected: CREATED | AUTHORISED | SENT_TO_POS
                                          --            | ACCEPTED | REJECTED | EXPIRED_NO_RESPONSE
  total_minor       INT64,

  -- additions for the fix
  idempotency_key   STRING,               -- session id plus counter, e.g. 6f1c9a02-1
  sent_to_pos_at    TIMESTAMP,            -- when the POS received it, not when the row was written
  deadline_at       TIMESTAMP,            -- NULL in legacy: there is no deadline
  resolved_at       TIMESTAMP,
  resolution_reason STRING,
  vendor_ref        STRING,               -- ktc_q_ plus 6 hex
  collection_number STRING,

  recorded_at       TIMESTAMP             -- when this snapshot row was appended
)
PARTITION BY DATE(recorded_at)
CLUSTER BY merchant_id, status;

-- ---------------------------------------------------------------------
-- payment
--
-- order_ref holds the display_id as text. There is no foreign key, which is
-- how the original has it, so every join below is a text join.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `five-505015.five.payment` (
  -- original columns
  id            STRING    NOT NULL,       -- uuid
  created_at    TIMESTAMP,
  state         STRING,                   -- legacy: CREATED | SUCCEEDED | FAILED
                                          -- corrected: AUTHORISED | CAPTURED | VOIDED | REFUNDED
  amount_minor  INT64,
  processor     STRING,                   -- cardproc
  processor_ref STRING,                   -- ch_ plus 16 alphanumerics
  order_ref     STRING,                   -- display_id, as text, no foreign key

  -- additions for the fix
  order_id      STRING,                   -- the kiosk_order uuid the original never stored
  authorised_at TIMESTAMP,
  captured_at   TIMESTAMP,
  voided_at     TIMESTAMP,

  recorded_at   TIMESTAMP
)
PARTITION BY DATE(recorded_at)
CLUSTER BY order_ref, state;

-- ---------------------------------------------------------------------
-- refund
--
-- Refunds are rows, not a payment state. Two rows for one payment_id is the
-- duplicate-refund exposure, visible in SQL.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `five-505015.five.refund` (
  id           STRING    NOT NULL,
  payment_id   STRING    NOT NULL,
  amount_minor INT64,
  reason       STRING,
  created_at   TIMESTAMP,
  recorded_at  TIMESTAMP
)
PARTITION BY DATE(recorded_at)
CLUSTER BY payment_id;

-- ---------------------------------------------------------------------
-- pos_event
--
-- Every interaction with Kitchry, in either direction. `id` is the original
-- bigserial. `payload` stays JSON so the rows look like the originals.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `five-505015.five.pos_event` (
  id               INT64  NOT NULL,
  order_display_id STRING NOT NULL,       -- display_id, as text, no foreign key
  event_type       STRING,                -- order.queued | order.accepted | order.rejected
  received_at      TIMESTAMP,
  payload          JSON,                  -- {"vendor_ref": "...", "reason": "...", ...}
  recorded_at      TIMESTAMP
)
PARTITION BY DATE(recorded_at)
CLUSTER BY order_display_id, event_type;

-- ---------------------------------------------------------------------
-- webhook_ingress
--
-- New table. This logging does not exist today, which is why nobody could
-- say whether the ORD-8842 acceptance webhook ever arrived.
--
-- The row is written the moment a request arrives, before the signature is
-- checked and before matching is attempted, so signature_result and
-- match_result both start at 'pending' — an addition to the documented value
-- sets, and the reason the row survives a request rejected with 401.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `five-505015.five.webhook_ingress` (
  id               STRING    NOT NULL,
  received_at      TIMESTAMP,
  raw_external_id  STRING,                -- exactly as it arrived, before any matching
  event_type       STRING,
  signature_result STRING,                -- pending | valid | invalid
  match_result     STRING,                -- pending | matched | unmatched
                                          -- | terminal_no_change | duplicate
  source_ip        STRING,
  recorded_at      TIMESTAMP
)
PARTITION BY DATE(recorded_at)
CLUSTER BY raw_external_id, match_result;
