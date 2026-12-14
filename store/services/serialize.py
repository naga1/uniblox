"""Turn Mongo documents into API representations (rename _id, drop internals)."""


def present_order(order: dict) -> dict:
    return {
        "id": order["_id"],
        "cart_id": order["cart_id"],
        "status": order["status"],
        "currency": order["currency"],
        "lines": order["lines"],
        "subtotal_cents": order["subtotal_cents"],
        "discount": order["discount"],
        "discount_cents": order["discount_cents"],
        "total_cents": order["total_cents"],
        "created_at": order["created_at"],
    }


def present_coupon(coupon: dict) -> dict:
    return {
        "code": coupon["_id"],
        "percent_off": coupon["percent_off"],
        "milestone": coupon["milestone"],
        "unlocked_at_order_count": coupon["unlocked_at_order_count"],
        "status": coupon["status"],
        "created_at": coupon["created_at"],
        "redeemed_order_id": coupon.get("redeemed_order_id"),
        "redeemed_at": coupon.get("redeemed_at"),
    }


def present_product(product: dict) -> dict:
    return {
        "id": product["_id"],
        "name": product["name"],
        "unit_price_cents": product["price_cents"],
        "available_quantity": product["stock"],
    }
