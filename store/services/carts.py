"""Cart lifecycle: open -> checked_out (terminal).

A cart stores only product ids and quantities, never prices. Prices and availability
are always read live from the catalog; the order created at checkout is the snapshot.

Cart edits use optimistic concurrency: each write is conditional on the cart still
being `open` and still having the `version` we read, so two concurrent edits cannot
silently overwrite each other, and no edit can land after checkout.
"""
import uuid
from datetime import datetime, timezone

from ..db import get_db
from ..errors import Conflict, NotFound, Unprocessable, ValidationFailed

CURRENCY = "USD"
MAX_EDIT_ATTEMPTS = 5
MAX_LINE_QUANTITY = 1000


def _now():
    return datetime.now(timezone.utc)


def create_cart() -> dict:
    now = _now()
    cart = {"_id": uuid.uuid4().hex, "status": "open", "items": [], "version": 0,
            "order_id": None, "created_at": now, "updated_at": now}
    get_db().carts.insert_one(cart)
    return cart


def load_cart(cart_id: str) -> dict:
    cart = get_db().carts.find_one({"_id": cart_id})
    if cart is None:
        raise NotFound("Cart not found.", {"cart_id": cart_id}, code="CART_NOT_FOUND")
    return cart


def _require_open(cart: dict):
    if cart["status"] != "open":
        raise Conflict("Cart has already been checked out and can no longer change.",
                       {"cart_id": cart["_id"], "order_id": cart["order_id"]},
                       code="CART_ALREADY_CHECKED_OUT")


def _load_product(product_id: str) -> dict:
    product = get_db().products.find_one({"_id": product_id})
    if product is None:
        raise Unprocessable("Product does not exist.", {"product_id": product_id},
                            code="PRODUCT_NOT_FOUND")
    return product


def _edit(cart_id: str, mutate):
    """Read-modify-write the item list with a version check; retry on a lost race."""
    db = get_db()
    for _ in range(MAX_EDIT_ATTEMPTS):
        cart = load_cart(cart_id)
        _require_open(cart)
        items = mutate([dict(i) for i in cart["items"]])
        result = db.carts.update_one(
            {"_id": cart_id, "status": "open", "version": cart["version"]},
            {"$set": {"items": items, "updated_at": _now()}, "$inc": {"version": 1}},
        )
        if result.matched_count == 1:
            return load_cart(cart_id)
        # Lost a race with another edit or with checkout: re-read and re-validate.
    raise Conflict("Cart is being modified concurrently; retry the request.",
                   {"cart_id": cart_id}, code="CART_CONCURRENT_MODIFICATION")


def _check_stock(product: dict, quantity: int):
    # Advisory only: inventory is not reserved by carts. The authoritative check is
    # the atomic decrement at checkout. This just stops obviously unfillable carts.
    if quantity > product["stock"]:
        raise Conflict("Requested quantity exceeds available inventory.",
                       {"product_id": product["_id"], "requested": quantity,
                        "available": product["stock"]},
                       code="INSUFFICIENT_STOCK")


def add_item(cart_id: str, product_id: str, quantity: int) -> dict:
    """Add quantity of a product; if it is already in the cart, quantities accumulate."""
    product = _load_product(product_id)

    def mutate(items):
        for item in items:
            if item["product_id"] == product_id:
                item["quantity"] += quantity
                if item["quantity"] > MAX_LINE_QUANTITY:
                    raise ValidationFailed(
                        f"A cart line may hold at most {MAX_LINE_QUANTITY} units.",
                        {"product_id": product_id, "resulting_quantity": item["quantity"]})
                _check_stock(product, item["quantity"])
                return items
        _check_stock(product, quantity)
        items.append({"product_id": product_id, "quantity": quantity})
        return items

    return _edit(cart_id, mutate)


def set_item_quantity(cart_id: str, product_id: str, quantity: int) -> dict:
    """Set the absolute quantity, adding the line if absent. Unlike add_item this is
    idempotent, so it is the safe operation for clients that retry on timeout."""
    product = _load_product(product_id)
    _check_stock(product, quantity)

    def mutate(items):
        for item in items:
            if item["product_id"] == product_id:
                item["quantity"] = quantity
                return items
        items.append({"product_id": product_id, "quantity": quantity})
        return items

    return _edit(cart_id, mutate)


def remove_item(cart_id: str, product_id: str) -> dict:
    def mutate(items):
        remaining = [i for i in items if i["product_id"] != product_id]
        if len(remaining) == len(items):
            raise NotFound("Product is not in this cart.", {"product_id": product_id},
                           code="CART_ITEM_NOT_FOUND")
        return remaining

    return _edit(cart_id, mutate)


def present_cart(cart: dict) -> dict:
    """Price the cart at *current* catalog prices and flag lines that cannot be filled."""
    ids = [i["product_id"] for i in cart["items"]]
    products = {p["_id"]: p for p in get_db().products.find({"_id": {"$in": ids}})}
    lines, subtotal, issues = [], 0, []
    for item in cart["items"]:
        product = products.get(item["product_id"])
        if product is None:
            issues.append({"code": "PRODUCT_NOT_FOUND", "product_id": item["product_id"]})
            continue
        line_total = product["price_cents"] * item["quantity"]
        subtotal += line_total
        if cart["status"] == "open" and item["quantity"] > product["stock"]:
            issues.append({"code": "INSUFFICIENT_STOCK", "product_id": product["_id"],
                           "requested": item["quantity"], "available": product["stock"]})
        lines.append({"product_id": product["_id"], "name": product["name"],
                      "unit_price_cents": product["price_cents"], "quantity": item["quantity"],
                      "line_total_cents": line_total, "available_quantity": product["stock"]})
    return {
        "id": cart["_id"],
        "status": cart["status"],
        "order_id": cart["order_id"],
        "currency": CURRENCY,
        "items": lines,
        "item_count": sum(line["quantity"] for line in lines),
        "subtotal_cents": subtotal,
        # Prices are indicative until checkout; issues predict checkout failures.
        # For a checked-out cart, the order (order_id) is the authoritative record.
        "issues": issues,
        "created_at": cart["created_at"],
        "updated_at": cart["updated_at"],
    }
