# Checkout & Rewards Service

Django REST Framework + MongoDB Atlas, accessed with **raw pymongo** (no ORM, no ODM).
Design reasoning lives in [DECISIONS.md](DECISIONS.md).

## Setup

Requires Python 3.11+ and a MongoDB **replica set**, because checkout uses multi-document
transactions. Any Atlas cluster, including the free M0 tier, is a replica set.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then set MONGODB_URI to your Atlas SRV string
python manage.py seed         # creates indexes + seeds 6 products (idempotent; --reset wipes data)
python manage.py runserver    # http://127.0.0.1:8000/api/...
```

Configuration (`.env`):

| Variable | Default | Meaning |
|---|---|---|
| `MONGODB_URI` | — | Atlas `mongodb+srv://...` connection string |
| `MONGODB_DB` | `uniblox_store` | Database name. Tests use `<MONGODB_DB>_test` and wipe it. |
| `COUPON_NTH_ORDER` (n) | `5` | Every n-th placed order unlocks one coupon |
| `COUPON_DISCOUNT_PERCENT` (x) | `10` | Percent off granted by coupons generated from now on |

## Tests

```bash
python manage.py test store
```

The tests run against the real cluster, using database `<MONGODB_DB>_test`, because the
guarantees they check come from Mongo transactions and unique indexes. Tests use `n=2`.
The concurrency tests (`store/tests/test_concurrency.py`) start several threads at a
barrier and fire competing HTTP requests:

- 8 carts race for a product with stock 3: exactly 3 orders, stock reaches 0 and never goes below.
- 6 simultaneous checkouts of one cart: one `201`, five `200` replays, one order, stock charged once.
- 5 checkouts race for one coupon: exactly one gets the discount. The rest get `409` and leave inventory untouched.
- 6 simultaneous admin coupon generations: exactly one coupon for the milestone.
- Concurrent adds to one cart never lose an update, and a cart edit racing its checkout either lands in the order or is rejected. The order always matches the cart's final contents.
- Reports taken continuously while coupon checkouts commit are each internally consistent (the redeemed-coupon count matches the discount in revenue).

## Seed data

| id | name | price | stock |
|---|---|---|---|
| `keyboard` | Mechanical Keyboard | 79.99 | 50 |
| `mouse` | Wireless Mouse | 25.99 | 100 |
| `monitor` | 27-inch Monitor | 249.99 | 20 |
| `headset` | Noise-Cancelling Headset | 149.99 | 30 |
| `cable` | USB-C Cable | 9.99 | 200 |
| `desk-mat-limited` | Limited Edition Desk Mat | 19.99 | **3** |

## API

All bodies are JSON. All amounts are **integer cents** (`*_cents`), and the currency is USD.
No trailing slashes.

### Error format

Every error has the same shape. Clients should branch on `code`; HTTP status gives the category.

```json
{"error": {"code": "INSUFFICIENT_STOCK", "message": "Insufficient inventory for one or more items.",
           "details": {"items": [{"product_id": "desk-mat-limited", "requested": 3, "available": 1}]}}}
```

| Status | Meaning | Codes |
|---|---|---|
| 400 | Malformed body / invalid field | `VALIDATION_ERROR`, `MALFORMED_JSON` |
| 404 | Resource in the URL path (or the route itself) doesn't exist | `CART_NOT_FOUND`, `CART_ITEM_NOT_FOUND`, `ORDER_NOT_FOUND`, `ROUTE_NOT_FOUND` |
| 409 | Request conflicts with current state (retrying unchanged won't help until state changes) | `INSUFFICIENT_STOCK`, `CART_ALREADY_CHECKED_OUT`, `COUPON_ALREADY_REDEEMED`, `NO_ELIGIBLE_MILESTONE`, `CART_CONCURRENT_MODIFICATION`, `COUPON_GENERATION_CONTENDED` |
| 422 | Well-formed body referencing something unusable | `PRODUCT_NOT_FOUND`, `COUPON_NOT_FOUND`, `EMPTY_CART` |
| 503 | Temporary database failure, or a transaction that could not settle in time. Nothing was committed, so retrying is safe. Includes `Retry-After`. | `SERVICE_UNAVAILABLE` |
| 500 | Unexpected bug | `INTERNAL_ERROR` |

### Catalog

**`GET /api/products`** → `200`
```json
{"products": [{"id": "cable", "name": "USB-C Cable", "unit_price_cents": 999, "available_quantity": 200}]}
```

### Carts

**`POST /api/carts`** (no body) → `201` with the cart representation:
```json
{"id": "9f1c…", "status": "open", "order_id": null, "currency": "USD",
 "items": [{"product_id": "cable", "name": "USB-C Cable", "unit_price_cents": 999, "quantity": 2,
            "line_total_cents": 1998, "available_quantity": 200}],
 "item_count": 2, "subtotal_cents": 1998, "issues": [],
 "created_at": "…", "updated_at": "…"}
```
Cart prices are **live**: they show the current catalog price. `issues` lists lines that
would fail checkout right now, for example `{"code": "INSUFFICIENT_STOCK", "product_id": …, "requested": 3, "available": 1}`.

**`GET /api/carts/{cart_id}`** → `200` cart | `404 CART_NOT_FOUND`

**`POST /api/carts/{cart_id}/items`** `{"product_id": "cable", "quantity": 2}` → `200` cart.
If the product is already in the cart, the quantities add up. A retried POST therefore adds twice.
- `400 VALIDATION_ERROR`: `quantity` must be a JSON integer from 1 to 1000, and the resulting line can't exceed 1000. Strings, floats and booleans are rejected.
- `422 PRODUCT_NOT_FOUND`, `404 CART_NOT_FOUND`
- `409 INSUFFICIENT_STOCK`: the resulting line quantity exceeds current stock. This is an early check only; stock is not reserved.
- `409 CART_ALREADY_CHECKED_OUT`

**`PUT /api/carts/{cart_id}/items/{product_id}`** `{"quantity": 5}` → `200` cart. Sets the absolute
quantity (1–1000) and adds the line if it isn't there. This call is **idempotent**, so use it instead
of POST when a client may retry. To remove a line, use DELETE.
- Same errors as adding an item.

**`DELETE /api/carts/{cart_id}/items/{product_id}`** → `200` cart | `404 CART_ITEM_NOT_FOUND` | `409 CART_ALREADY_CHECKED_OUT`

### Checkout & orders

**`POST /api/carts/{cart_id}/checkout`** `{"coupon_code": "SAVE10-1A2B3C4D"}` (body optional) →

- `201` + order: the order was created by this request. Response header `Idempotent-Replayed: false`.
- `200` + **the same order**: the cart was already checked out by an earlier request with the
  same coupon (or with no coupon). Header `Idempotent-Replayed: true`. It is safe to retry on a timeout.
- `409 CART_ALREADY_CHECKED_OUT`: already checked out, but with a different coupon.
  `details.order_id` points to the existing order.
- `409 INSUFFICIENT_STOCK` (`details.items` lists every short line), `409 COUPON_ALREADY_REDEEMED`,
  `422 COUPON_NOT_FOUND`, `422 EMPTY_CART`, `404 CART_NOT_FOUND`.
  If any of these happen, nothing changes: the cart stays open, stock is untouched and the coupon stays available.

```json
{"id": "4b7e…", "cart_id": "9f1c…", "status": "placed", "currency": "USD",
 "lines": [{"product_id": "headset", "name": "Noise-Cancelling Headset", "unit_price_cents": 14999,
            "quantity": 1, "line_total_cents": 14999}],
 "subtotal_cents": 14999,
 "discount": {"coupon_code": "SAVE10-1A2B3C4D", "percent_off": 10, "amount_cents": 1499},
 "discount_cents": 1499, "total_cents": 13500, "created_at": "…"}
```

**`GET /api/orders/{order_id}`** → `200` order | `404 ORDER_NOT_FOUND`

### Administrative operations (everything under `/api/admin/`)

Authentication is not implemented. In production these routes would require an admin role.

**`POST /api/admin/coupons/generate`** (no body) → `201` coupon, for the lowest milestone that has been reached but not yet rewarded:
```json
{"code": "SAVE10-1A2B3C4D", "percent_off": 10, "milestone": 1, "unlocked_at_order_count": 5,
 "status": "available", "created_at": "…", "redeemed_order_id": null, "redeemed_at": null}
```
- `409 NO_ELIGIBLE_MILESTONE`: `details` has `orders_placed`, `coupons_generated` and `next_milestone_at_order`.

**`GET /api/admin/coupons`** → `200` `{"coupons": [ … ]}` (all coupons and their status, for reconciliation)

**`GET /api/admin/report`** → `200` (read-only)
```json
{"currency": "USD", "total_orders": 3,
 "gross_revenue_cents": 37994, "total_discount_cents": 1499, "net_revenue_cents": 36495,
 "products": [{"product_id": "cable", "name": "USB-C Cable", "quantity_sold": 3, "gross_revenue_cents": 2997}],
 "coupons": {"generated": 1, "available": 0, "redeemed": 1}}
```

### Walkthrough (curl)

```bash
API=http://127.0.0.1:8000/api
CART=$(curl -s -XPOST $API/carts | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s -XPOST $API/carts/$CART/items -H 'Content-Type: application/json' -d '{"product_id":"headset","quantity":1}'
curl -s -XPOST $API/carts/$CART/checkout -H 'Content-Type: application/json' -d '{}' -i   # 201
curl -s -XPOST $API/carts/$CART/checkout -H 'Content-Type: application/json' -d '{}' -i   # 200, same order
curl -s -XPOST $API/admin/coupons/generate
curl -s $API/admin/report
```
