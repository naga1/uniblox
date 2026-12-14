"""Checkout: the only place inventory, coupons and orders change together.

Everything happens inside ONE MongoDB multi-document transaction (store.db.run_in_transaction):

  1. Claim the cart: open -> checked_out (conditional write). This is also the
     idempotency gate: the cart id is the idempotency key for checkout.
  2. Read products, verify every line can be filled.
  3. Decrement each product's stock with a conditional `stock >= qty` update.
  4. If a coupon was supplied, claim it: available -> redeemed (conditional write).
  5. Insert the order with a full price/discount snapshot.

If any step raises, the transaction aborts and *all* of the above is rolled back: the
cart is open again, stock is untouched, and the coupon is still available. Concurrent
transactions touching the same cart/product/coupon document hit a WriteConflict; the
loser is retried from step 1 by with_transaction() and then observes the winner's
committed state (cart already checked out / less stock / coupon redeemed).
"""
import uuid
from datetime import datetime, timezone

from ..db import get_db, run_in_transaction
from ..errors import Conflict, NotFound, Unprocessable
from ..money import apply_discount, percent_discount
from .carts import CURRENCY


def normalize_coupon_code(code):
    return code.strip().upper() if code else None


def checkout(cart_id: str, coupon_code: str | None = None):
    """Returns (order_document, created). created=False means an idempotent replay."""
    coupon_code = normalize_coupon_code(coupon_code)
    order_id = uuid.uuid4().hex  # stable across with_transaction retries of this call

    def txn(s, db):
        now = datetime.now(timezone.utc)

        # 1. Claim the cart. Returns the pre-update document (items as of our snapshot).
        cart = db.carts.find_one_and_update(
            {"_id": cart_id, "status": "open"},
            {"$set": {"status": "checked_out", "order_id": order_id, "updated_at": now},
             "$inc": {"version": 1}},
            session=s,
        )
        if cart is None:
            return _replay(db, s, cart_id, coupon_code)

        if not cart["items"]:
            raise Unprocessable("Cannot check out an empty cart.", {"cart_id": cart_id},
                                code="EMPTY_CART")

        # 2. Validate every line against current catalog data, reporting all problems.
        ids = [i["product_id"] for i in cart["items"]]
        products = {p["_id"]: p for p in db.products.find({"_id": {"$in": ids}}, session=s)}
        missing = [pid for pid in ids if pid not in products]
        if missing:
            raise Unprocessable("Cart contains products that no longer exist.",
                                {"product_ids": missing}, code="PRODUCT_NOT_FOUND")
        shortages = [
            {"product_id": i["product_id"], "requested": i["quantity"],
             "available": products[i["product_id"]]["stock"]}
            for i in cart["items"] if i["quantity"] > products[i["product_id"]]["stock"]
        ]
        if shortages:
            raise Conflict("Insufficient inventory for one or more items.",
                           {"items": shortages}, code="INSUFFICIENT_STOCK")

        # 3. Decrement stock. The `$gte` guard makes overselling impossible even if the
        #    read above were stale; within a snapshot transaction it never is.
        lines, subtotal = [], 0
        for item in cart["items"]:
            product = products[item["product_id"]]
            result = db.products.update_one(
                {"_id": product["_id"], "stock": {"$gte": item["quantity"]}},
                {"$inc": {"stock": -item["quantity"]}}, session=s,
            )
            if result.modified_count != 1:
                raise Conflict("Insufficient inventory for one or more items.",
                               {"items": [{"product_id": product["_id"]}]},
                               code="INSUFFICIENT_STOCK")
            line_total = product["price_cents"] * item["quantity"]
            subtotal += line_total
            lines.append({"product_id": product["_id"], "name": product["name"],
                          "unit_price_cents": product["price_cents"],
                          "quantity": item["quantity"], "line_total_cents": line_total})

        # 4. Claim the coupon (only after everything else validated; rollback covers it anyway).
        discount = None
        discount_cents = 0
        if coupon_code:
            coupon = db.coupons.find_one_and_update(
                {"_id": coupon_code, "status": "available"},
                {"$set": {"status": "redeemed", "redeemed_order_id": order_id,
                          "redeemed_at": now}},
                session=s,
            )
            if coupon is None:
                if db.coupons.find_one({"_id": coupon_code}, session=s) is None:
                    raise Unprocessable("Coupon code does not exist.",
                                        {"coupon_code": coupon_code}, code="COUPON_NOT_FOUND")
                raise Conflict("Coupon has already been redeemed.",
                               {"coupon_code": coupon_code}, code="COUPON_ALREADY_REDEEMED")
            discount_cents = percent_discount(subtotal, coupon["percent_off"])
            discount = {"coupon_code": coupon_code, "percent_off": coupon["percent_off"],
                        "amount_cents": discount_cents}

        # 5. Persist the order snapshot. Payment is treated as succeeding with the commit.
        order = {
            "_id": order_id, "cart_id": cart_id, "status": "placed", "currency": CURRENCY,
            "lines": lines, "subtotal_cents": subtotal, "discount": discount,
            "discount_cents": discount_cents,
            "total_cents": apply_discount(subtotal, discount_cents),
            "created_at": now,
        }
        db.orders.insert_one(order, session=s)
        return order, True

    return run_in_transaction(txn)


def _replay(db, s, cart_id, coupon_code):
    """The cart is not open: either unknown, or already checked out by an earlier
    request. A retry of the *same* request returns the original order; a different
    request (different coupon) is a conflict rather than a silent mismatch."""
    cart = db.carts.find_one({"_id": cart_id}, session=s)
    if cart is None:
        raise NotFound("Cart not found.", {"cart_id": cart_id}, code="CART_NOT_FOUND")
    order = db.orders.find_one({"_id": cart["order_id"]}, session=s)
    original_coupon = order["discount"]["coupon_code"] if order["discount"] else None
    if original_coupon != coupon_code:
        raise Conflict("Cart was already checked out with different parameters.",
                       {"cart_id": cart_id, "order_id": order["_id"],
                        "original_coupon_code": original_coupon},
                       code="CART_ALREADY_CHECKED_OUT")
    return order, False


def get_order(order_id: str) -> dict:
    order = get_db().orders.find_one({"_id": order_id})
    if order is None:
        raise NotFound("Order not found.", {"order_id": order_id}, code="ORDER_NOT_FOUND")
    return order
