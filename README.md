# five — order integrity service

A backend that sits between a self-service kiosk and a third-party point of
sale (Kitchry). It is a reference implementation built around a real defect:
an order that was charged and never made.

Everything here runs locally with no GCP credentials, and the third party is
bundled as a fake, so the whole case is demonstrable end to end with nobody
else involved.

---

## The case

A customer orders at a kiosk, pays by card, and the order is forwarded to the
merchant's POS, which puts it on the kitchen display.

The production flow:

```
kiosk POST /orders   -> backend -> POST /v2/orders to Kitchry -> 202 queued
kiosk POST /payments -> backend charges the card              -> 200 SUCCEEDED
kiosk shows "order confirmed", prints a receipt
Kitchry sends order.accepted / order.rejected by webhook, asynchronously
```

**The defect.** 202 from Kitchry means *queued*, not *accepted*. The
confirmation screen is triggered by the payment result, not by anything the
POS says. ORD-8842 was charged GBP 24.60, the acceptance webhook never
arrived, and nothing in the system reacted: no retry, no timeout, no alert, no
refund. The order sat on status `NEW` for days while the customer held a
receipt for food that was never made. `NEW` was also the status of an order
created a second ago and never paid for, so nothing could tell the two apart.

**Two more.** Inbound webhooks were matched to orders inside a fixed 30 minute
window and silently discarded outside it — a legitimate acceptance that
arrived at 34 minutes was thrown away. And webhooks were not deduplicated and
carried no stable event id, so a replayed `order.rejected` could refund a
customer twice.

## The fix

Authorise the card at the tap, send the order to the POS, and capture only
when the POS says it accepted. If the POS rejects or never answers, the
authorisation is voided and the customer is not charged.

```
POST /orders    -> CREATED             nothing is sent anywhere yet
POST /payments  -> AUTHORISED (money held) -> SENT_TO_POS -> 202, deadline set
                   the kiosk polls; it is not told anything is confirmed
order.accepted  -> ACCEPTED            -> capture
order.rejected  -> REJECTED            -> void
deadline passes -> EXPIRED_NO_RESPONSE -> void
```

**Note where the POS send moves.** Under `LEGACY_FLOW` the order is forwarded
to Kitchry during `POST /orders`, exactly as the contract has it today — the
kitchen has the order before the card has been touched. That has two
consequences the old flow never handled: an order abandoned at the payment
screen is already on the pass, and Kitchry can reject an order while the
customer is still paying, after which the payment goes through anyway on an
order that is already `CANCELLED`, with nothing captured at rejection time to
refund. The corrected flow will not put an order on the pass before the card
is authorised, so the send happens in `POST /payments`.

The sweeper runs every minute and resolves anything past its deadline. Before
expiring an order it asks Kitchry once what it thinks — that single call is
what separates "Kitchry never accepted" from "Kitchry accepted and the webhook
was lost". A lost webhook must not cost the customer their food; a POS that
never accepted must not cost them their money.

---

## Running it

Python 3.12.

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
```

The service as it ships is **contract v2.4 as it stands** — all four proposed
changes default to off:

```bash
.venv/bin/uvicorn app.main:app --port 8080
```

Everything on, with demo-friendly timings:

```bash
STORE=memory ACCEPT_DEADLINE_SECONDS=10 TEST_DELAY_SCALE=0.01 \
  POS_IDEMPOTENCY_KEY=true WEBHOOK_EVENT_ID=true \
  MATCH_WITHOUT_WINDOW=true POS_STATUS_LOOKUP=true \
  .venv/bin/uvicorn app.main:app --port 8080
```

The broken flow, for comparison:

```bash
LEGACY_FLOW=true TEST_DELAY_SCALE=0.01 .venv/bin/uvicorn app.main:app --port 8080
```

Interactive API docs are at `/docs`. Health and the current flag state are at
`/healthz`.

### Tests

```bash
.venv/bin/python -m pytest
```

122 tests, memory store, no network. They cover every legal and illegal state
transition, both status vocabularies, deduplication, the signature failure
path, the 30 minute window with and without it, late acceptance, the sweeper
and its status fallback, the retry schedule, the duplicate-refund exposure,
and the record shapes against the original schema.

### A five-minute demo

```bash
# 1. the incident, on the contract as it stands
LEGACY_FLOW=true TEST_DELAY_SCALE=0.01 .venv/bin/uvicorn app.main:app --port 8080
# create an order, pay with test_behaviour "silent"
#   -> 200 SUCCEEDED, a collection number, status NEW, money gone

# 2. the same thing, fixed
ACCEPT_DEADLINE_SECONDS=10 TEST_DELAY_SCALE=0.01 POS_STATUS_LOOKUP=true \
  .venv/bin/uvicorn app.main:app --port 8080
# create, pay with "silent", poll, POST /internal/sweep
#   -> EXPIRED_NO_RESPONSE, payment VOIDED, nothing charged
```

The Postman collection does exactly this, with assertions. See below.

---

## The state machine

```
CREATED  ──▶ AUTHORISED ──▶ SENT_TO_POS ──┬──▶ ACCEPTED             (terminal)
                                          ├──▶ REJECTED             (terminal)
                                          └──▶ EXPIRED_NO_RESPONSE  (terminal)
```

| State | Meaning | Terminal |
|---|---|---|
| `CREATED` | order record created, nothing sent | no |
| `AUTHORISED` | card authorised, amount held, nothing captured | no |
| `SENT_TO_POS` | 202 received from Kitchry, waiting, deadline set | no |
| `ACCEPTED` | `order.accepted` received, triggers capture | yes |
| `REJECTED` | `order.rejected` received, triggers void | yes |
| `EXPIRED_NO_RESPONSE` | deadline passed with no acceptance, triggers void | yes |

Transitions are enforced by an explicit guard in
[`app/state_machine.py`](app/state_machine.py). An illegal transition raises
and is logged as `ILLEGAL_TRANSITION` at ERROR; it is never silently ignored.
Nothing leaves a terminal state — an event arriving for an order that is
already terminal is recorded and changes nothing. That is the late-acceptance
case, and it is handled explicitly rather than by accident.

Payment state lives on the `payment` row and only there. The order never
carries it, because "was the customer charged?" is a question about the
payment:

```
AUTHORISED ──▶ CAPTURED ──▶ REFUNDED
     └───────▶ VOIDED
```

Refunds are rows in `refund`, not a payment state, exactly as in the original
schema.

### Two status vocabularies

`kiosk_order.status` in the original takes `NEW | ACCEPTED | CANCELLED` and
nothing else. Under `LEGACY_FLOW` that is exactly what is written. The
corrected flow writes the state machine's own values.

| Legacy | Corrected |
|---|---|
| `NEW` | `CREATED`, `AUTHORISED`, `SENT_TO_POS` |
| `ACCEPTED` | `ACCEPTED` |
| `CANCELLED` | `REJECTED`, `EXPIRED_NO_RESPONSE` |

The first row is the entire argument for the change: `NEW` collapsed four
distinct situations — nothing sent yet, card authorised, waiting on the POS,
and paid-but-never-accepted — into one word, so nothing could tell them apart.
Showing both vocabularies side by side is the demonstration, not an
inconsistency.

`payment.state` gets the same treatment. The original takes
`CREATED | SUCCEEDED | FAILED`, which has no way to say "money is held but not
taken" — the state the whole fix depends on.

| Legacy | Corrected |
|---|---|
| `CREATED` | `AUTHORISED` |
| `SUCCEEDED` | `CAPTURED`, `REFUNDED` (the refund is a row in `refund`) |
| `FAILED` | `VOIDED` |

---

## Contract v2.4, and the four proposed changes

The current contract with Kitchry does four things that the incident depended
on. Each is reproduced faithfully, and each fix sits behind its own flag so it
can be demonstrated on its own rather than as a single lump. **All four
default to `false`.**

| Flag | Change | What breaks with it off |
|---|---|---|
| `POS_IDEMPOTENCY_KEY` | send `Idempotency-Key: {order_id}` on `POST /v2/orders`; a repeat returns the original 202 and `vendor_ref` | The contract sends no key. A retry after a 5xx or timeout that Kitchry actually processed queues a **second kitchen order**. The kitchen makes it twice; the customer paid once. |
| `WEBHOOK_EVENT_ID` | webhooks carry `event_id`; deduplicate on it | The payload has no stable id, and Kitchry guarantees neither ordering nor at-most-once delivery. A replayed `order.rejected` **refunds the customer twice** — two rows in `refund` for one payment. |
| `MATCH_WITHOUT_WINDOW` | match on `external_id` against any non-terminal order | Webhooks are matched inside a fixed 30 minute window measured from `created_at` and discarded outside it with `POS_WEBHOOK_UNMATCHED`. **A legitimate acceptance at 34 minutes is thrown away** and the order is never resolved. |
| `POS_STATUS_LOOKUP` | enable `GET /v2/orders/{external_id}` and call it before expiring an order | There is no status endpoint (the fake answers 501). A **lost webhook is indistinguishable from a POS that never accepted**, so an order Kitchry did accept is expired anyway and the customer loses the food. |

`LEGACY_FLOW=true` forces all four off no matter what the environment says, so
a legacy run is the contract exactly rather than a half-fixed hybrid.

Other parts of the contract, implemented as specified:

* **Idempotency key in the body, not a header.** `POST /orders` takes
  `idempotency_key` in the request body. The format in the case is the kiosk
  session id plus a counter, e.g. `6f1c9a02-1`. Replaying it returns the
  original order. Scoped to the merchant.
* **Retries.** On a 5xx or timeout from Kitchry the send is retried twice, at
  1s and then 3s. If the third attempt fails, `POST /payments` returns 502 and
  the authorisation is released. `POS_ORDER_SEND_START` is logged per attempt
  with `attempt=1|2|3`.

---

## Endpoints

### Kiosk

| | |
|---|---|
| `POST /orders` | Creates the order. Returns 201 with `order_id`, `display_id`, `total_minor`, `status`. Replaying `idempotency_key` returns the original. Prices come from a hardcoded SKU catalogue in [`app/catalogue.py`](app/catalogue.py). |
| `POST /payments` | Authorises the card, then sends the order to Kitchry. Returns **202** with `status: SENT_TO_POS` and a `poll_after_ms` hint. No collection number: nothing is confirmed. Under `LEGACY_FLOW` it returns **200 SUCCEEDED** with a collection number, which is the defect. |
| `GET /orders/{order_id}` | What the kiosk polls. Returns the status and, once terminal, the outcome, the reason where there is one, and the collection number only when `ACCEPTED`. |

### Kitchry

| | |
|---|---|
| `POST /webhooks/kitchry` | HMAC-SHA256 over the raw body, signature in `X-Kitchry-Signature`, secret in `KITCHRY_WEBHOOK_SECRET`. |

### Internal — three scheduled jobs, all behind `X-Internal-Secret`

| | |
|---|---|
| `POST /internal/sweep` | Resolves every `SENT_TO_POS` order past its deadline. Idempotent. Every minute. |
| `POST /internal/healthcheck` | Pings Kitchry, emits `POS_HEALTHCHECK`. Every minute. |
| `POST /internal/rollup?day=` | Emits `DAILY_ROLLUP` per merchant. Daily. |
| `GET /healthz` and `GET /health` | Liveness, plus the current flow and flags. No secret. Same handler on both paths — see the Cloud Run note below. |

### The fake POS — `/fake-kitchry`, in its own module, not part of the service

`POST /fake-kitchry/v2/orders` returns `202 {"status": "queued", "received_at",
"vendor_ref"}`, honours an `Idempotency-Key` header, and takes an optional
`test_behaviour`, either in the body or as an `X-Test-Behaviour` header (the
header wins).

> **`test_behaviour` is a test affordance, not a contract field.** No such
> field exists in Kitchry's real API. It is there so a tester can force any
> outcome from the POS, including the ones that caused the incident.

| Value | Behaviour |
|---|---|
| `accept_fast` | `order.accepted` after ~2s (the default when absent) |
| `accept_slow` | `order.accepted` after ~45s |
| `accept_late` | `order.accepted` after ~35 min — past any sane deadline, and past the 30 minute window |
| `reject` | `order.rejected` after ~3s with `reason: ITEM_UNAVAILABLE` |
| `silent` | 202 and then nothing, ever. This is ORD-8842 |
| `duplicate_accept` | the same `order.accepted` twice, same `event_id` |
| `bad_signature` | `order.accepted` with an invalid HMAC |
| `error_5xx` | 503 instead of 202, to exercise the retry path |

`GET /fake-kitchry/v2/orders/{external_id}` returns `queued | accepted |
rejected`, or 404 with `status: unknown`. It answers **501** unless
`POS_STATUS_LOOKUP` is on, because it is not part of the contract today.

`TEST_DELAY_SCALE` multiplies every simulated duration — these delays, the POS
retry backoff, and the 30 minute matching window — so a demo does not have to
wait 35 real minutes. At `0.01`, `accept_late` fires at ~21s and the window is
~18s.

---

## Data

**Firestore** is the source of truth and the low-latency store, overwritten in
place: it holds current state. **BigQuery** is the analytics mirror,
append-only: every state change appends a row with the same `id` plus a
`recorded_at`, so current state is the latest row per id.

That difference is deliberate. The incident behind this case could not be
reconstructed precisely because nothing anywhere recorded *when* things
changed — only what they had ended up as.

BigQuery writes never block or fail the request path: they happen after the
Firestore write, on a background task, and any error is caught and logged. If
`BIGQUERY_ENABLED` is false, nothing is imported and nothing is called.

Collections and tables share the schema's names: `kiosk_order`, `payment`,
`refund`, `pos_event`, and the new `webhook_ingress`. Column names are the
original column names, including the awkward ones — `payment.order_ref` and
`pos_event.order_display_id` both hold a `display_id` as text with no foreign
key, and neither `kiosk_order` nor `payment` has a currency column even though
the log lines carry one. Those are weaknesses of the original design, and
reproducing them keeps this honest against the case.

Columns the fix needs are added and marked as additions rather than mixed in
silently. On `kiosk_order`: `idempotency_key`, `sent_to_pos_at`,
`deadline_at`, `resolved_at`, `resolution_reason`, `vendor_ref`,
`collection_number`. `sent_to_pos_at` is the important one — `created_at` is
when the row was written, not when the POS received the order, and the gap
between them is why acceptance latency cannot be measured today.

* [`schema/bigquery.sql`](schema/bigquery.sql) — the DDL, ready to paste into
  the BigQuery console
* [`schema/mapping.md`](schema/mapping.md) — the Firestore to BigQuery field
  mapping, and what is deliberately not stored
* [`schema/queries.sql`](schema/queries.sql) — worked analytical queries:
  orders charged but never accepted with total value, the distribution of time
  between `sent_to_pos_at` and acceptance, webhooks whose signature failed,
  webhooks discarded by the 30 minute window, late acceptances, duplicate
  refunds, duplicate kitchen orders, and the daily rollup discrepancy

`STORE=memory` selects an in-process implementation behind the same interface,
so the service runs locally with no GCP credentials. It is what the tests and
the Postman collection run against.

---

## Logging

Structured JSON to stdout, one object per line, parsed natively by Cloud
Logging. Every record carries `service`, `severity`, `event` and `timestamp`,
and the payload keys are spelled the way the original log spells them —
`merchant` and `device` rather than `merchant_id` and `device_id`, `vendor`
rather than `vendor_name`, `sig` rather than `signature_result`. Diffing this
output against `backend-events.log` should be recognisable line for line.

Three services emit: `order-service`, `payment-service`, `pos-gateway`.

### Events from the original log

| Event | Service | Payload |
|---|---|---|
| `ORDER_CREATED` | order-service | `order_id`, `display_id`, `merchant`, `device`, `total_minor`, `currency`, `status` |
| `POS_ORDER_SEND_START` | pos-gateway | `display_id`, `vendor`, `endpoint`, `attempt` |
| `POS_ORDER_SENT` | pos-gateway | `display_id`, `vendor`, `http`, `duration_ms`, `vendor_ref`, `body` |
| `POS_WEBHOOK_RECEIVED` | pos-gateway | `display_id`, `vendor`, `event_type`, `vendor_ref`, `sig` |
| `POS_WEBHOOK_HANDLED` | pos-gateway | `display_id`, `event_type`, `action`, `note` |
| `POS_WEBHOOK_UNMATCHED` | pos-gateway | WARNING. `display_id`, `event_type`, `note`, `action` |
| `PAYMENT_INTENT_CREATED` | payment-service | `order_ref`, `amount_minor`, `currency`, `processor` |
| `PAYMENT_SUCCEEDED` | payment-service | `order_ref`, `amount_minor`, `processor_ref`, `duration_ms` |
| `ORDER_CONFIRMED_TO_KIOSK` | order-service | `display_id`, `http`, `collection_number` |
| `ORDER_STATE` | order-service | DEBUG. `display_id`, `status`, `accepted_at`, `paid` |
| `ORDER_ACCEPTED` | order-service | `display_id`, `accepted_at`, `status`, `elapsed_from_send_ms` |
| `ORDER_REJECTED` | order-service | `display_id`, `status`, `reason` |
| `REFUND_INITIATED` | payment-service | `order_ref`, `amount_minor`, `reason`, `trigger` |
| `REFUND_SUCCEEDED` | payment-service | `order_ref`, `amount_minor`, `processor_ref` |
| `POS_HEALTHCHECK` | pos-gateway | `vendor`, `http`, `duration_ms` |
| `DAILY_ROLLUP` | order-service | `merchant`, `orders`, `accepted`, `cancelled`, `paid` |

### New events, where the corrected flow does something the original had no name for

`WEBHOOK_INGRESS` (pos-gateway, logged before signature validation and before
matching), `WEBHOOK_DEDUPED`, `PAYMENT_AUTHORISED`, `PAYMENT_CAPTURED`,
`PAYMENT_VOIDED`, `POS_ORDER_SEND_FAILED`, `ORDER_EXPIRED_NO_RESPONSE`,
`LATE_POS_ACCEPT` (WARNING), `ILLEGAL_TRANSITION` (ERROR), `SWEEP_RUN`.

`ORDER_ACCEPTED` carries `elapsed_from_send_ms`, measured from
`sent_to_pos_at`. `LATE_POS_ACCEPT` is an acceptance arriving for an order
that is already terminal, and it is a WARNING because it is the signal that
the deadline is set too short.

### Two deliberate deviations

* The original writes `WARN`; this writes `WARNING`, because that is the token
  Cloud Logging's `LogSeverity` accepts. Nothing else about the severity
  differs.
* Where the original log line has its own `event` payload field holding the
  vendor's event type (`order.accepted`), this writes it as `event_type`. A
  JSON object cannot have two `event` keys, and the record's `event` field
  must hold the event name. `event_type` is the name the schema already uses
  for that value, in `pos_event.event_type` and `webhook_ingress.event_type`.

### The daily rollup

In the original log it read `orders=241 accepted=236 cancelled=3 paid=239`.
That does not balance: 239 orders were resolved but 241 were created, so two
were paid for and resolved neither way. Nobody noticed, because nothing in the
rollup said anything was wrong. Here, `paid` exceeding `accepted + cancelled`
is logged at WARNING with the gap spelled out.

### Identifier formats

`display_id` is `ORD-8842`. `vendor_ref` is `ktc_q_` plus 6 hex characters.
`processor_ref` is `ch_` plus 16 alphanumerics. `processor` is always
`cardproc`. The merchant in the case is `4f2a-camden`; the device and
`channel_id` are `kiosk-cmdn-01`.

---

## Webhook processing order

The order of the steps is the point, so
[`app/services/webhooks.py`](app/services/webhooks.py) is written in that
order and nothing short-circuits it.

1. **Ingress.** Log `WEBHOOK_INGRESS` and write the `webhook_ingress` row
   before signature validation and before matching: the raw `external_id`, the
   event type, the source IP, a timestamp. Never the signature, never the full
   body. `signature_result` and `match_result` start at `pending`.
2. **Signature.** Validate the HMAC, log `POS_WEBHOOK_RECEIVED` with
   `sig=valid|invalid` either way. Invalid gets 401 — and the ingress row
   survives, with the ingress id returned in the 401 body.
3. **Deduplicate** on `event_id`, if `WEBHOOK_EVENT_ID` is on. A repeat is
   recorded as `WEBHOOK_DEDUPED` and has no side effect.
4. **Match** by `external_id`. With `MATCH_WITHOUT_WINDOW` on there is no time
   window at all. With it off, the fixed 30 minute window applies and anything
   outside it is discarded with `POS_WEBHOOK_UNMATCHED`.
5. **Apply** the transition, or record that the order was already terminal and
   nothing changed.

Any request with a valid signature gets a 200, even when it changed nothing,
so the sender does not retry pointlessly.

---

## Postman

[`postman/five.postman_collection.json`](postman/five.postman_collection.json)
and
[`postman/five.postman_environment.json`](postman/five.postman_environment.json).
Import both, select the environment, and point `baseUrl` at localhost or a
Cloud Run URL.

Use the **Collection Runner**, one folder at a time, with a delay of about
500 ms — several requests re-run themselves to poll, and that only works in
the Runner. Requests are chained: `order_id`, `display_id` and `total_minor`
are captured into the environment as you go.

| Folder | Shows | Server |
|---|---|---|
| 1. Happy path | create, pay, poll until `ACCEPTED`, captured only then | fixed |
| 2. Silent POS (ORD-8842) | the incident, resolved: sweep, `EXPIRED_NO_RESPONSE`, void | fixed |
| 3. Rejection | the reason surfaced, the hold voided, no refund row | fixed |
| 4. Late acceptance | sweep expires it, the acceptance lands, `LATE_POS_ACCEPT`, no re-capture | fixed |
| 5. Duplicate webhook | the same `event_id` twice, one capture | fixed |
| 6. Bad signature | 401, and the `webhook_ingress` row still exists | fixed |
| 7. Idempotency | the same key twice returns the same order | fixed |

Idempotency keys are minted in the contract's own format — the kiosk session
id plus a counter, `6f1c9a02-1` — by a pre-request script, not as random
UUIDs. A session expires after five idle minutes and the counter restarts
with it, so a Runner execution looks like one customer at the terminal. The
replay request in folder 7 deliberately does not mint a new key: same
session, same counter, because it is the same order attempt.
| 8. Legacy mode | the same silent scenario charged and stuck on `NEW` | as-is |
| 9. Contract as-is | all four contract weaknesses, each failing | as-is |

**fixed** — folders 1 to 7:

```bash
STORE=memory ACCEPT_DEADLINE_SECONDS=10 TEST_DELAY_SCALE=0.01 \
  POS_IDEMPOTENCY_KEY=true WEBHOOK_EVENT_ID=true \
  MATCH_WITHOUT_WINDOW=true POS_STATUS_LOOKUP=true \
  .venv/bin/uvicorn app.main:app --port 8080
```

**as-is** — folders 8 and 9:

```bash
STORE=memory LEGACY_FLOW=true TEST_DELAY_SCALE=0.01 \
  .venv/bin/uvicorn app.main:app --port 8080
```

Both folders that need a specific mode check `/health` first and fail loudly
if the service is in the wrong one.

---

## Configuration

Environment variables only, all read in [`app/config.py`](app/config.py).

| Variable | Default | Meaning |
|---|---|---|
| `STORE` | `memory` | `memory` or `firestore` |
| `BIGQUERY_ENABLED` | `false` | mirror every write to BigQuery |
| `BIGQUERY_DATASET` | `five` | dataset name |
| `GCP_PROJECT` | *(empty)* | project id for Firestore and BigQuery |
| `LEGACY_FLOW` | `false` | run the broken flow, and force all four proposal flags off |
| `ACCEPT_DEADLINE_SECONDS` | `120` | how long an order waits in `SENT_TO_POS` before the sweeper resolves it |
| `KITCHRY_WEBHOOK_SECRET` | `dev-webhook-secret` | HMAC secret for inbound webhooks |
| `KITCHRY_BASE_URL` | `self` | `self` dispatches to the bundled fake in-process; any http(s) URL points at a real Kitchry |
| `INTERNAL_SECRET` | `dev-internal-secret` | `X-Internal-Secret` for the three internal jobs |
| `TEST_DELAY_SCALE` | `1.0` | multiplies every simulated duration: fake POS delays, POS retry backoff, and the 30 minute matching window |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `PORT` | `8080` | set by Cloud Run |
| `POS_IDEMPOTENCY_KEY` | `false` | see the flag table above |
| `WEBHOOK_EVENT_ID` | `false` | " |
| `MATCH_WITHOUT_WINDOW` | `false` | " |
| `POS_STATUS_LOOKUP` | `false` | " |

Set the two secrets for real in Secret Manager. The defaults exist so the
thing runs on a laptop, not because they are safe.

---

## Deploying to Cloud Run

The repository builds to a single-stage slim Python 3.12 image running as a
non-root user, binding `0.0.0.0` on `$PORT`. Deployment itself is the Cloud
Run to GitHub integration, configured in the console — there are no deploy
scripts here on purpose.

The project `five-505015` is new, so nothing is enabled on it.

### APIs to enable

In *APIs & Services → Enable APIs and services*:

* Cloud Run Admin API — `run.googleapis.com`
* Cloud Build API — `cloudbuild.googleapis.com` (the GitHub integration builds
  with it)
* Artifact Registry API — `artifactregistry.googleapis.com` (where the image
  lands)
* Cloud Firestore API — `firestore.googleapis.com`
* BigQuery API — `bigquery.googleapis.com`
* Cloud Scheduler API — `cloudscheduler.googleapis.com`
* Secret Manager API — `secretmanager.googleapis.com`
* Cloud Logging API — `logging.googleapis.com`

### Roles for the Cloud Run runtime service account

Create a dedicated service account (for example `five-run@five-505015.iam.gserviceaccount.com`)
rather than using the default compute one, and grant it:

| Role | Why |
|---|---|
| `roles/datastore.user` | read and write Firestore documents |
| `roles/bigquery.dataEditor` | stream rows into the `five` dataset |
| `roles/bigquery.jobUser` | required alongside the above for streaming inserts |
| `roles/secretmanager.secretAccessor` | read `KITCHRY_WEBHOOK_SECRET` and `INTERNAL_SECRET` |
| `roles/logging.logWriter` | granted by default, but check it is there |

The Cloud Build service account additionally needs `roles/run.admin` and
`roles/iam.serviceAccountUser` to deploy revisions, which the console grants
when you set up the GitHub integration.

When the build runs from a GitHub repository connected through Developer
Connect, that same build service account also needs
`roles/developerconnect.readTokenAccessor`. Without it the build fails at
`FETCHSOURCE`, before Docker is ever invoked, with
`Permission 'developerconnect.gitRepositoryLinks.fetchReadToken' denied` — and
because the service is created with `gcr.io/cloudrun/placeholder` while the
first build runs, the symptom is a healthy-looking service serving Google's
sample page rather than an obvious failure.

### Three things that surprise people on Cloud Run

**The BigQuery mirror needs CPU always allocated.** Deploy with
`--no-cpu-throttling` (or "CPU is always allocated" in the console). The
mirror deliberately does not block the request path: it schedules the insert
as a background task and returns. Cloud Run's default is to allocate CPU only
while a request is being processed, so that task is descheduled the moment the
response is sent and the insert never runs. Nothing errors, nothing is logged,
and the tables stay empty — which is precisely the class of silent,
unmonitored failure this whole service exists to talk about. Verified on this
project: with throttling on, one order produced three of its eight expected
rows, the survivors being the ones that caught a later request's CPU window.

### Two more things that surprise people on Cloud Run

**`/healthz` does not reach the container on a `*.run.app` URL.** Google's
frontend swallows that exact lowercase path and returns its own HTML 404. The
giveaway is that `/Healthz` with a capital H returns the application's JSON
404 quite happily. The liveness endpoint is therefore served on `/health` as
well — call that one on run.app, or put a custom domain in front.

**Set `max instances = 1` while demonstrating.** The fake Kitchry keeps its
queue in process memory, so with several instances a status lookup can land on
an instance that never saw the order, answer 404, and have the sweeper expire
an order the POS actually accepted. The same applies twice over to
`STORE=memory`. `min instances = 1` is also worth it: the sweeper runs every
minute and a cold start each time is waste.

### Resources to create

1. **Firestore** — create the database in Native mode, region `europe-west2`.
   Collections are created on first write. Two composite indexes are needed;
   Firestore will offer to create them from the error message the first time
   each query runs, or create them up front:
   * `kiosk_order`: `merchant_id` ascending, `idempotency_key` ascending
   * `kiosk_order`: `deadline_at` ascending (single field, usually automatic)
2. **BigQuery** — run [`schema/bigquery.sql`](schema/bigquery.sql) in the
   console. It creates the `five` dataset and the five tables.
3. **Secret Manager** — one secret each for `KITCHRY_WEBHOOK_SECRET` and
   `INTERNAL_SECRET`, referenced as environment variables on the Cloud Run
   service.
4. **Cloud Scheduler** — three jobs, all HTTP POST with an
   `X-Internal-Secret` header:
   * `five-sweep` — `* * * * *` → `/internal/sweep`
   * `five-healthcheck` — `* * * * *` → `/internal/healthcheck`
   * `five-rollup` — `5 0 * * *` → `/internal/rollup`
5. **Cloud Run service** — connect the GitHub repository, build from the
   `Dockerfile`, and set the environment variables from the table above.
   Minimum instances 1 is worth it: the sweeper needs the service warm every
   minute anyway.

### Building the image locally

```bash
docker build -t five .
docker run --rm -p 8080:8080 -e STORE=memory five
```

---

## Choices worth naming

These were genuinely ambiguous. Each took the simpler option.

* **The fake POS is dispatched in-process.** `KITCHRY_BASE_URL=self` sends the
  request through the ASGI app rather than over the network, so no
  self-addressed URL has to be configured and nothing extra has to run. Any
  http(s) value points at a real Kitchry instead.
* **A failed send leaves the order in `AUTHORISED`.** The state machine in the
  brief has no edge out of `AUTHORISED` for a POS that would not take the
  order, so nothing was invented: the authorisation is voided, the kiosk gets
  a 502, and the order stays put. A follow-up would add a terminal
  `SEND_FAILED` state.
* **Terminal orders are still matched.** The brief says to match against any
  non-terminal order; matching terminal ones too is what makes
  `LATE_POS_ACCEPT` possible at all. Without it a late acceptance would be
  indistinguishable from an unmatched one, which is the failure being fixed.
* **A malformed body with a valid signature returns 200.** The signature
  proves the sender is genuine, and retrying will not fix its payload.
* **An unreachable POS resolves the order the safe way.** If the status lookup
  itself fails, the order is expired and voided rather than left holding the
  customer's money.
* **`webhook_ingress` starts at `pending`.** The row is written before the
  signature is checked, so `signature_result` and `match_result` need a value
  that means "not yet known". It is an addition to the documented value sets,
  and it is the reason a 401 still leaves a row behind.
* **`TEST_DELAY_SCALE` also scales the retry backoff and the matching window.**
  It is 1.0 in production, where the retries are at 1s and 3s and the window is
  exactly 30 minutes. A scale of 0 leaves the window at its real size, since
  "no waiting at all" would otherwise make every webhook late.
* **Payment processing is simulated.** There is no PSP integration and the
  service holds no card data. Swapping in a real processor means replacing four
  methods in [`app/services/payments.py`](app/services/payments.py).
* **Order idempotency is read-then-write, and that is a race.**
  `OrderService.create` queries for the key and then writes if it found
  nothing, so two retries arriving within milliseconds of each other — which
  is the normal shape of a retry, not an exotic one — can both read "not
  found" and create two orders. It is correct at the volume this runs at and
  wrong under real concurrency. The fix is not large and the pattern is
  already in the codebase: `claim_event_id` makes the key the document id and
  uses Firestore's `create()`, which fails if the document exists and is
  therefore an atomic compare-and-set. Deliberately not done here, because
  demonstrating the case does not need it.
* **The display_id counter is a single document.** `counters/display_id` is
  incremented in a transaction on every order, which serialises order creation
  and runs into Firestore's roughly one-write-per-second-per-document ceiling.
  This, not the idempotency lookup, is what would fall over first. Real
  options are a sharded counter or giving up strictly sequential `ORD-####`
  ids; both cost more than the case is worth, and `ORD-8842` appearing in the
  data is the point.
* **Order line items are not stored.** `kiosk_order` has `total_minor` and no
  line table, so lines are priced, sent to Kitchry and dropped. Same for
  currency: neither original table has a column for it, so GBP is a constant.
  Both are noted in [`schema/mapping.md`](schema/mapping.md) rather than fixed
  silently.

---

## Layout

```
app/
  config.py             every environment variable, in one place
  domain.py             the records, shaped to the original schema
  status_vocabulary.py  the two status vocabularies and the mapping between them
  state_machine.py      the transition guard
  identifiers.py        display_id, vendor_ref, processor_ref formats
  catalogue.py          the hardcoded SKUs
  logging_setup.py      structured JSON, and the event catalogue
  context.py            wiring; the one place LEGACY_FLOW is read
  flows/                corrected.py and legacy.py, side by side
  services/             orders, payments, webhooks, sweeper, jobs, kitchry_client
  store/                the interface, memory, firestore, and the BigQuery mirror
  routers/              kiosk, webhooks, internal, health
  fake_kitchry/         the third-party stand-in, fenced off under /fake-kitchry
schema/                 BigQuery DDL, the field mapping, worked queries
postman/                the collection and its environment
tests/                  pytest, memory store, no network
```
