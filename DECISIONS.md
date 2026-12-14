# DECISIONS

Stack: Django REST Framework for HTTP. MongoDB Atlas accessed with raw pymongo; there is
no ORM and nothing in Django's `DATABASES`. All correctness guarantees come from three
MongoDB mechanisms, so it helps to name them first:

1. **Multi-document transactions** with snapshot reads and majority writes (`store/db.py::run_in_transaction`).
2. **Conditional single-document writes**: `update_one({... "status": "open"}, ...)`, `{"stock": {"$gte": q}}`.
   The filter and the write are atomic for that document.
3. **Unique indexes** (`orders.cart_id`, `coupons.milestone`) as a last line of defence.

---

## 1. Invariants

| # | Invariant | Where it is enforced |
|---|---|---|
| I1 | A product's stock never goes negative, so the store never sells more than it has. | `checkout.py` step 3: `update_one({"_id", "stock": {"$gte": qty}}, {"$inc": -qty})` inside the checkout transaction |
| I2 | A cart produces **at most one order**. | Checkout step 1 moves the cart `open → checked_out` with a conditional write. Unique index on `orders.cart_id` as a backstop |
| I3 | Checkout is all-or-nothing. An order exists ⇔ its cart is `checked_out` ⇔ its stock was decremented ⇔ its coupon (if any) is `redeemed`. | Every one of these writes happens in one transaction. Any raised error aborts all of them |
| I4 | A coupon is redeemed by at most one order, and a failed checkout never consumes it. | Conditional `available → redeemed` write inside the checkout transaction (I3 covers rollback) |
| I5 | Each milestone gets at most one coupon, and coupons generated ≤ ⌊orders placed / n⌋. | `coupons.py` eligibility check plus unique index on `coupons.milestone` |
| I6 | An order is an immutable snapshot: `subtotal = Σ unit_price × qty`, `total = max(0, subtotal − discount)`, all integers. | `checkout.py` step 5. Nothing in the code updates an order after insert |
| I7 | A checked-out cart can no longer change. | Every cart edit is conditional on `status: "open"` (`carts.py::_edit`) |
| I8 | Cart lines reference existing products with integer quantities from 1 to 1000. | `serializers.py` (strict integer) + `carts.py::_load_product` |
| I9 | The report is a pure, read-only function of `orders` and `coupons`, read at one consistent point in time. | `reports.py`: aggregations only, inside a snapshot transaction |

A useful whole-system check: for each product, `initial stock = current stock + Σ quantity across that product's order lines`.

---

## 2. Ambiguities and chosen semantics

| Question | Choice |
|---|---|
| A price changes after an item was added to a cart | The cart stores **no prices**. Cart views show live prices. Checkout charges the **price at checkout time** and writes it into the order. |
| Availability drops after an item was added | Carts do **not reserve stock**. Add-to-cart rejects quantities above current stock (early feedback only). Checkout is the authoritative check: it fails with `409 INSUFFICIENT_STOCK` listing **every** short line, and the cart stays open so the client can fix it. `GET cart` shows the same problems ahead of time in `issues`. |
| Which orders count toward "every n-th order"? | Every successfully placed order, including orders that used a coupon. Failed checkouts never count (no order exists). |
| What is a milestone? | Milestone k is reached when order k·n is placed. It stays eligible indefinitely until a coupon is generated for it. |
| How many coupons does one admin call generate? | At most **one**, for the lowest unrewarded milestone. If the admin falls behind, they call again (each call is a deliberate, auditable act). |
| Who may use a coupon? | There are no customers in scope, so a coupon is a **bearer code** usable by any cart, once. |
| Coupon scope | One coupon per order. It applies to the whole order subtotal. No minimum order and no expiry. |
| Coupon percent if `x` changes later | Frozen on the coupon when it is generated. |
| Coupon code case | Case-insensitive (normalised to upper case). |
| Retrying checkout with a *different* coupon | Not treated as a replay: `409 CART_ALREADY_CHECKED_OUT` with the existing `order_id`. Returning the old order silently would hide that the coupon was ignored. |
| Quantity 0 on update | Rejected. DELETE removes a line. One way to remove keeps the contract unambiguous. |
| Retried "add item" | `POST /items` adds the quantity again (increment semantics). `PUT /items/{product_id}` is an idempotent absolute set and upsert; that is the retry-safe call. |
| Can a coupon make an order free? | Only if x = 100. The total is clamped at 0 and never goes negative. |

---

## 3. Material design decisions

## Decision: Checkout is one multi-document transaction

**Context:** Checkout changes four kinds of documents (cart, N products, coupon, order). A failure partway through must not leave stock decremented without an order, or a coupon burned for a failed checkout.

**Options considered:**
(a) A MongoDB transaction around everything.
(b) Single-document atomic operations in sequence, with compensating actions on failure (a saga).
(c) Embed stock into one "inventory" document so everything is one atomic write.
(d) Application-level locks (e.g. a lock collection or Redis).

**Choice:** (a). Each step inside the transaction is also a *conditional* write, so each step re-checks its own precondition.

**Why:** (b) has windows where state is inconsistent and visible. Compensation can itself fail (a crash between decrement and compensate leaks stock forever), and coupons would need a "held" state plus a cleanup job. (c) serialises the whole store on one document. (d) adds an external dependency and lock-expiry edge cases while the database can already do this. Atlas is a replica set, so transactions are available at no extra infrastructure cost.

**Consequences:** Correctness follows from MongoDB's write-conflict detection. Under contention, the losing transaction is retried by `with_transaction()`, which costs latency on hot SKUs (see §8). Transactions need a replica set, so a bare standalone `mongod` won't run checkout.

## Decision: The cart is the idempotency key for checkout

**Context:** Clients retry checkout after timeouts. A retry must not create a second order or charge stock twice. This includes a retry that arrives while the first request is still in flight.

**Options considered:**
(a) An `Idempotency-Key` header with a stored request fingerprint and response.
(b) Use the cart itself: a cart can be checked out once, so "checkout cart C" is naturally idempotent.
(c) Do nothing and rely on the client.

**Choice:** (b). The first step of the transaction is a conditional write `open → checked_out`. If it matches nothing, the cart is already checked out, so we load its order and return it (`200`, `Idempotent-Replayed: true`). If the coupon differs from the original request, we return `409`.

**Why:** It needs no extra collection, TTL or key-scoping rules, and it can't be bypassed by a client that forgets the header. The in-flight case works too: the concurrent attempt hits a WriteConflict on the cart document and is retried. By then the first attempt has committed, so the retry sees `checked_out` and replays.

**Consequences:** Idempotency covers exactly one operation, checkout. "Create cart" is not idempotent; a retry creates an extra empty cart, which is harmless. "Add item" (POST) is not idempotent by design; PUT is the idempotent alternative. A general `Idempotency-Key` mechanism is deferred.

## Decision: Live cart pricing, snapshot at checkout

**Context:** Prices can change between add-to-cart and checkout. Orders must explain their totals forever.

**Options considered:**
(a) Capture the price when the item is added and honour it at checkout.
(b) Price at checkout time and snapshot into the order.
(c) (b) plus a client precondition (`expected_total_cents`) that fails checkout if the price moved.

**Choice:** (b). The order stores `name`, `unit_price_cents`, `quantity` and `line_total_cents` per line, plus subtotal, the discount object (code, percent, amount) and total.

**Why:** (a) lets a stale cart lock in an old price indefinitely, which is an exploitable gap with no cart expiry. With (b) the price the customer sees (cart view and checkout response) is the price charged. The order snapshot makes history independent of later catalog edits (tested in `test_order_snapshot_survives_catalog_changes`).

**Consequences:** A customer may pay a price that moved after they last viewed the cart. (c) is the planned mitigation and is cheap to add: compare inside the transaction and raise `409 PRICE_CHANGED`. It is deferred.

## Decision: No inventory reservation in carts

**Context:** Must never oversell. Must also decide what "available" means while items sit in carts.

**Options considered:**
(a) Reserve stock on add-to-cart, with TTL expiry.
(b) Decrement only at checkout, atomically and conditionally.

**Choice:** (b), plus an early, advisory stock check on add or update.

**Why:** Reservations need expiry, a sweeper and abandoned-cart handling. They also let a non-paying client hold scarce stock. The assignment's invariant is "don't sell more than available", and the atomic `$gte` decrement inside the transaction guarantees that on its own.

**Consequences:** A cart that looked fillable can fail at checkout. The error lists every short line, and `GET cart` predicts it through `issues`.

## Decision: Coupons are generated explicitly, one per call, guarded by a unique index

**Context:** "Every n-th order makes a coupon available", generated through an admin request, exactly once per milestone, even under concurrent admin calls.

**Options considered:**
(a) Auto-generate inside the checkout transaction when the order count crosses k·n.
(b) Admin endpoint that computes eligibility from `count(orders)` and `count(coupons)`, then inserts the coupon for milestone `count(coupons)+1`.
(c) Like (b), but behind a lock document.

**Choice:** (b), with a unique index on `coupons.milestone`. A `DuplicateKeyError` means a concurrent call won that milestone, so we re-evaluate (bounded to 5 attempts).

**Why:** The spec asks for an admin operation. (a) would also need a global order counter written by every checkout, which serialises all checkouts on one document. The unique index makes double-generation impossible regardless of timing. Eligibility is read outside a transaction, which is safe because orders are never deleted: the order count only grows, so a stale read can only *under*-estimate eligibility and never creates an ineligible coupon.

**Consequences:** `count_documents` on orders is O(orders), which is fine at this scale (§8 covers scaling). If order cancellation is ever added, this monotonicity argument breaks and needs revisiting.

## Decision: No global order sequence

**Context:** A natural first design numbered orders with a counter document (`$inc` per checkout) and derived milestones from it.

**Options considered:** (a) a counter document incremented in the checkout transaction; (b) no counter, with orders identified by UUID and counted when needed.

**Choice:** (b).

**Why:** With (a), *every* checkout writes the same document, so any two concurrent checkouts conflict, even for unrelated products, and one must retry. With (b), checkouts only conflict when they share a product, cart or coupon.

**Consequences:** No human-friendly sequential order numbers. Counting orders is a query rather than a lookup.

## Decision: Optimistic concurrency for cart edits

**Context:** Two tabs edit one cart, or an edit races a checkout.

**Options considered:** (a) `$push`/`$inc` atomic array operators; (b) read-modify-write guarded by `version` and `status: "open"`; (c) transactions for edits.

**Choice:** (b), with up to 5 retries, then `409 CART_CONCURRENT_MODIFICATION`.

**Why:** Edits need validation that depends on the current line (accumulated quantity vs stock). A version check expresses that simply and can't lose an update. The `status: "open"` filter means an edit can never land after checkout. If a checkout transaction has claimed the cart but not yet committed, the edit waits; then it either fails (cart checked out) or proceeds (checkout aborted). A transaction would be heavier and gives nothing extra for a single document.

**Consequences:** Under heavy same-cart contention the client may see a 409 and must retry, which is acceptable for a cart.

## Decision: No payment abstraction

**Context:** Payment is out of scope. Should it be faked?

**Options considered:** (a) treat a committed checkout as paid; (b) add a `PaymentGateway` interface with a fake that can fail.

**Choice:** (a).

**Why:** A real payment call can't take part in a database transaction. Putting a fake call inside the transaction would suggest a design that wouldn't work with a real provider. Done properly, payment changes the state machine (`pending_payment → placed/failed`), which is scope this timebox can't do well. A half-built version would hide more than it shows.

**Consequences:** Production evolution: checkout creates the order as `pending_payment` (stock and coupon held by that order), payment is authorised with the order id as the provider's idempotency key, and a confirmation or timeout handler moves it to `placed` or releases stock and coupon in a transaction. Reporting would then count only `placed` orders.

## Decision: Tests run against real MongoDB

**Context:** The invariants live in transactions, write conflicts and unique indexes.

**Options considered:** mongomock or an in-memory fake; real Atlas (`<db>_test` database).

**Choice:** Real MongoDB.

**Why:** mongomock has no transactions or write-conflict semantics, so concurrency tests against it would pass for an incorrect implementation, which defeats their purpose.

**Consequences:** Tests need network access and an Atlas URI. They are slower (seconds, not milliseconds).

---

## 4. Transactions, concurrency and idempotency

**Checkout transaction** (`store/services/checkout.py`), using snapshot read concern and majority write concern:

1. `find_one_and_update(cart {status: open} → checked_out)`. This claims the cart and returns the items as of our snapshot. No match means the replay path.
2. Read products and validate (existence, stock). Collect all shortages.
3. For each line, `update_one({stock: {$gte: q}}, {$inc: -q})`.
4. If a coupon was given, `find_one_and_update(coupon {status: available} → redeemed)`.
5. `insert_one(order)`.

**Why races are safe.** MongoDB transactions take a document-level write intent on first write. A second transaction writing the same document gets a `WriteConflict`, which is labelled `TransientTransactionError`; `with_transaction()` then re-runs the whole callback against a fresh snapshot. Every decision in checkout is based on a document that the same transaction also *writes* (the cart, each purchased product, the coupon). Two transactions that decide on the same data must therefore conflict, and the loser re-decides on the winner's committed state. This rules out write skew. Concretely:

| Race | Outcome |
|---|---|
| Two carts buy the last unit | Both write the product document; one conflicts, retries, sees stock 0 and gets `409 INSUFFICIENT_STOCK`. Its cart claim and coupon claim are rolled back. |
| The same cart is checked out twice concurrently (retry storm) | Both write the cart; the loser retries, finds it `checked_out` and replays the winner's order (`200`). |
| Two carts use one coupon | Both write the coupon; the loser retries and gets `409 COUPON_ALREADY_REDEEMED`. Its stock decrements are rolled back. |
| A cart edit races checkout | Checkout's cart write conflicts with a committed edit, so it retries and checks out the *new* contents. Or the edit's `status: open` filter fails and it gets `409 CART_ALREADY_CHECKED_OUT`. The order never mixes old and new cart contents. |
| Two admins generate a coupon | The unique index on `milestone` lets exactly one insert succeed. The other re-evaluates and gets `409 NO_ELIGIBLE_MILESTONE`. |
| A report runs during checkouts | The snapshot transaction reads orders and coupons at one instant, so a coupon is never "redeemed" without its order in revenue. |

**Retries and lost responses.** If the server commits but the client never receives the response, the client retries and gets the same order (`200`). If the commit outcome is unknown to the server (network blip during commit), pymongo retries `commitTransaction`, which is idempotent on the server. A domain error (stock, coupon, empty cart) is *not* retried; it aborts the transaction and becomes an HTTP 4xx.

Every row in this table is backed by a test in `store/tests/test_concurrency.py`. The cart-edit race test asserts that the cart's final contents always equal the order's lines. The report test takes reports continuously while coupon checkouts commit and asserts `total_discount = redeemed × per-order discount` in every one. With the snapshot transaction removed from `reports.py`, it failed in 3 of 3 runs.

---

## 5. Money and rounding

- All amounts are integers in **cents** (`*_cents` in storage and API). No floats or decimals are stored or computed. Currency is fixed to USD.
- `line_total = unit_price_cents × quantity`; `subtotal = Σ line_total`.
- `discount = floor(subtotal × percent / 100)` in integer arithmetic. It is computed once per order on the subtotal, not per line, so there is no allocation rounding. Flooring means a fractional cent always goes to the customer's disadvantage by less than 1¢, and the discount can never exceed the subtotal.
- `total = max(0, subtotal − discount)`.
- Report figures are integer sums of stored order fields, so `gross − discounts = net` holds exactly.
- Deferred: if partial refunds per line are needed, the order discount must be allocated across lines (largest-remainder method) and stored per line.

## 6. Error model

- One envelope: `{"error": {"code", "message", "details"}}`. `code` is a stable contract, `message` is for humans, and `details` carries structured data (short lines with requested and available quantities, the existing `order_id`, the next milestone).
- Status categories: **400** the request itself is malformed; **404** the resource in the URL doesn't exist; **409** valid, but conflicts with current state (stock, coupon used, cart already checked out, no eligible milestone); **422** well-formed, but the body references something unusable (unknown product or coupon, empty cart).
- Quantities are validated **strictly**: `"2"`, `2.0`, `true` are rejected, not coerced.
- Infrastructure failures (pymongo errors, including a transaction that keeps conflicting until `with_transaction` gives up) map to **503 `SERVICE_UNAVAILABLE`** with `Retry-After`. Nothing was committed, so a retry is safe. Unknown routes return `404 ROUTE_NOT_FOUND`, and unexpected bugs return `500 INTERNAL_ERROR`, both in the same envelope.
- Checkout replay uses `200` vs `201` plus the `Idempotent-Replayed` header, so a client can tell "created now" from "already existed".

## 7. Implemented vs deferred

**Implemented:** everything in the brief's API list, plus `GET /api/products` and `GET /api/admin/coupons` (needed to discover ids and reconcile). Transactional checkout, idempotent replay, milestone coupons, consistent read-only report, a seed command, and tests for the races listed in §4.

**Deliberately deferred:**
- Authentication and authorization. Admin routes are grouped under `/api/admin/` so a single permission class can protect them.
- Payment, order cancellation and refunds (see the payment decision).
- A price-change precondition (`expected_total_cents`).
- Inventory reservation and cart expiry or cleanup.
- An admin catalog API (restock, price changes). Tests change products directly in the database.
- A general `Idempotency-Key` for non-checkout POSTs.
- Coupon expiry, per-customer coupons, pagination, rate limiting, structured logging and metrics, OpenAPI spec (the README documents the API instead).
- Tuning of transaction retry and timeouts: `with_transaction` retries for up to 120 s, which is longer than a sensible HTTP timeout.

## 8. Multiple instances and production scale

- **Multiple app instances already work.** There is no in-process state or lock. All coordination is in MongoDB (transactions, conditional writes, unique indexes), so N stateless Django workers behind a load balancer keep every invariant. Each process holds one pooled `MongoClient`.
- **Hot SKUs.** Every buyer of one product writes one document, so a flash sale becomes a write-conflict retry storm. Options in order of effort: add backoff and a bounded `with_transaction` timeout; split stock across K bucket documents and decrement a random bucket with enough stock; move to a reservation queue for designated hot items.
- **Counting.** Replace `count_documents(orders)` with a counter maintained asynchronously (change stream → stats document) or with sharded counters. Coupon eligibility can tolerate the lag because, as long as orders are append-only, a lagging count can only delay a coupon, never create an ineligible one.
- **Reporting.** Full-collection aggregation in a snapshot transaction won't scale, and long transactions hit the 60 s snapshot window. Move to incrementally maintained daily aggregates (change streams or `$merge`) or an analytics store, keeping orders as the source of truth.
- **Sharding.** Shard `orders` by hashed `cart_id` and `carts` by `_id`. Checkout becomes a cross-shard transaction (supported, but costlier), so keep the write set small, as it is now.
- **Timeouts.** Set `maxCommitTimeMS` and a transaction deadline below the HTTP timeout so a client retry always meets a settled state.
- **Payments and side effects.** Use an outbox written in the checkout transaction for emails and payment capture, so external effects happen exactly once after commit.

## 9. How AI tools were used

I used Claude Code (Claude Opus) in the terminal as a pair programmer. Before any code was
generated, I set two constraints:
- **The stack:** Django REST Framework, MongoDB Atlas, and **raw pymongo with no ORM or ODM**.
  I wanted every query and every atomicity guarantee visible in the code, not hidden in a library.
- **The scope:** build only what the brief asks for and document the rest as deferred.

Within those constraints, the AI drafted the service layer, views, tests, README and an initial version
of this document. It also proposed the transaction-based checkout and the cart-as-idempotency-key
approach. I treated all of that as a draft to verify, not as finished work.

**How I validated it**
- I read every module and traced each invariant in §1 to the line that enforces it.
- I ran the full suite against a real Atlas cluster (23 tests).
- I ran a **mutation check**: I removed the `stock >= qty` guard and the shortage check in
  `checkout.py`, and the oversell test failed (`8 != 3`). This shows the concurrency test can detect
  a broken implementation rather than passing by luck. Then I restored the code.
  I did the same for reporting: running the report without its snapshot transaction made the
  report-during-checkout test fail in 3 of 3 runs. A report counted a coupon as redeemed before
  its order's discount appeared in revenue.
- I smoke-tested the running server with curl: checkout `201`, then a retry gives `200` with
  `Idempotent-Replayed: true`, string quantity → `400`, malformed JSON → `400 MALFORMED_JSON`.

**Where I corrected, rejected or redirected AI output**
- **Persistence approach (redirected).** I told it to use raw pymongo rather than an ODM such as
  MongoEngine or Djongo, and to keep Django's `DATABASES` empty. As a result, the checkout transaction,
  conditional updates and unique indexes are written out explicitly in `store/db.py` and
  `store/services/checkout.py`, so I can point to exactly where each invariant holds.
- **Global order counter (rejected).** An early design numbered orders with a counter document
  incremented inside every checkout and derived coupon milestones from it. I rejected it because
  every checkout would write the same document: two unrelated checkouts would always write-conflict
  and one would have to retry. Orders now use UUIDs, and milestones come from `count(orders)`, which
  is safe because orders are append-only (see "No global order sequence").
- **Retry safety of cart edits (corrected).** The first version of `PUT /items/{product_id}` only
  updated an existing line and returned 404 otherwise. When I checked retry behaviour, I noticed
  a retried `POST /items` adds the quantity twice and there was no retry-safe alternative. I changed
  PUT to an idempotent absolute set that adds the line if needed, and added a test that repeats it.
- **Mock database for tests (rejected).** An in-memory mock such as mongomock would make tests fast
  and offline, but it has no transactions or write conflicts. The concurrency tests would pass even
  for an implementation that oversells, so the tests run against a real Atlas `_test` database.

The business semantics in §2 (live pricing, no reservation, one coupon per admin call, bearer coupons,
409 on a retry with a different coupon) are my decisions. The AI's suggestions were inputs to them.

## 10. With two more hours, I would first examine

**Benchmarking: p50, p95 and p99 latency under realistic and adversarial load.** The tests prove
the invariants hold under contention. They don't show what contention *costs*, and in this design
the cost is hidden in `with_transaction()` retries, which only appear as tail latency.

1. **Setup.** Run gunicorn with several workers against Atlas, and drive it with a load generator
   (Locust or k6) from a machine near the cluster's region, so network round-trips don't dominate.
2. **Scenarios**, each run at increasing concurrency (10 → 50 → 200 virtual users):
   - *Spread load:* checkouts across all products, so there are few write conflicts. This is the baseline.
   - *Hot SKU:* everyone buys the limited product. This is the worst case for write-conflict retries.
   - *Coupon contention:* many checkouts presenting the same coupon.
   - *Retry storm:* clients re-sending the same checkout, to measure replay cost.
   - *Mixed:* cart edits and admin report calls alongside checkouts.
3. **Measure** p50 / p95 / p99 latency per endpoint, throughput, and error rate by code (`409` vs
   `503`). Also count transaction retries per checkout so tail latency can be explained, not just observed.
4. **Verify after every run** that the invariants still hold: `initial stock = current stock + units sold`,
   redeemed coupons = orders with a discount, and the report matches the orders.

What I expect the numbers to show, and what I'd do about them:
- p50 should be roughly flat across scenarios. Hot-SKU p99 should grow with concurrency because of
  conflict retries. If it approaches the HTTP timeout, I'd bound `with_transaction`'s retry window,
  add `maxCommitTimeMS`, and return a fast `503` (already mapped) rather than a slow success.
- If the report's p99 grows with order volume (full aggregation inside a snapshot transaction),
  that is the trigger for pre-aggregated reporting (§8).
- If cart edits show `CART_CONCURRENT_MODIFICATION` under load, I'd revisit the retry budget in `_edit`.

---

*Approximate time spent:* **about 4.5 hours**
- ~1 h: reading the brief, listing invariants and ambiguities, choosing the transaction and idempotency design
- ~1.5 h: implementation with AI assistance (service layer, API, seed)
- ~1 h: tests, including the concurrency tests and a mutation check against Atlas
- ~1 h: reviewing generated code, README and DECISIONS.md
