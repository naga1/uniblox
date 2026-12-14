"""Read-only sales summary computed directly from orders and coupons.

Runs inside a snapshot-read transaction so orders and coupons are read at the same
instant (e.g. an order committing mid-report can't be counted in revenue but missing
from coupon redemptions). Nothing is written.
"""
from ..db import run_in_transaction


def sales_summary() -> dict:
    def txn(s, db):
        totals = next(db.orders.aggregate([{"$group": {
            "_id": None,
            "orders": {"$sum": 1},
            "gross": {"$sum": "$subtotal_cents"},
            "discounts": {"$sum": "$discount_cents"},
            "net": {"$sum": "$total_cents"},
        }}], session=s), {"orders": 0, "gross": 0, "discounts": 0, "net": 0})

        by_product = list(db.orders.aggregate([
            {"$unwind": "$lines"},
            {"$group": {"_id": "$lines.product_id",
                        "quantity": {"$sum": "$lines.quantity"},
                        "gross": {"$sum": "$lines.line_total_cents"}}},
            {"$sort": {"_id": 1}},
        ], session=s))
        names = {p["_id"]: p["name"] for p in db.products.find(
            {"_id": {"$in": [r["_id"] for r in by_product]}}, {"name": 1}, session=s)}

        coupon_counts = {r["_id"]: r["count"] for r in db.coupons.aggregate(
            [{"$group": {"_id": "$status", "count": {"$sum": 1}}}], session=s)}

        return {
            "currency": "USD",
            "total_orders": totals["orders"],
            "gross_revenue_cents": totals["gross"],
            "total_discount_cents": totals["discounts"],
            "net_revenue_cents": totals["net"],
            "products": [{"product_id": r["_id"], "name": names.get(r["_id"]),
                          "quantity_sold": r["quantity"], "gross_revenue_cents": r["gross"]}
                         for r in by_product],
            "coupons": {
                "generated": sum(coupon_counts.values()),
                "available": coupon_counts.get("available", 0),
                "redeemed": coupon_counts.get("redeemed", 0),
            },
        }

    return run_in_transaction(txn)
