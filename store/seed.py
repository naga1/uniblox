from .db import ensure_indexes

PRODUCTS = [
    {"_id": "keyboard", "name": "Mechanical Keyboard", "price_cents": 7999, "stock": 50},
    {"_id": "mouse", "name": "Wireless Mouse", "price_cents": 2599, "stock": 100},
    {"_id": "monitor", "name": "27-inch Monitor", "price_cents": 24999, "stock": 20},
    {"_id": "headset", "name": "Noise-Cancelling Headset", "price_cents": 14999, "stock": 30},
    {"_id": "cable", "name": "USB-C Cable", "price_cents": 999, "stock": 200},
    # Deliberately scarce, to demonstrate oversell protection.
    {"_id": "desk-mat-limited", "name": "Limited Edition Desk Mat", "price_cents": 1999, "stock": 3},
]


def seed(db, reset=False):
    if reset:
        for name in ("products", "carts", "orders", "coupons"):
            db.drop_collection(name)
    ensure_indexes(db)
    for product in PRODUCTS:
        # $setOnInsert: re-running seed never resets live stock or prices.
        db.products.update_one({"_id": product["_id"]}, {"$setOnInsert": product}, upsert=True)
