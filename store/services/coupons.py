"""Milestone coupons.

Milestone k (k = 1, 2, ...) is reached when the k*n-th order has been placed.
An admin call generates a coupon for the LOWEST reached-but-unrewarded milestone;
one call generates at most one coupon. The unique index on `coupons.milestone`
guarantees at most one coupon per milestone even if admins call concurrently.
"""
import secrets
from datetime import datetime, timezone

from django.conf import settings
from pymongo.errors import DuplicateKeyError

from ..db import get_db
from ..errors import Conflict

MAX_ATTEMPTS = 5


def generate_coupon() -> dict:
    n, percent = settings.COUPON_NTH_ORDER, settings.COUPON_DISCOUNT_PERCENT
    db = get_db()
    for _ in range(MAX_ATTEMPTS):
        orders_placed = db.orders.count_documents({})
        generated = db.coupons.count_documents({})  # milestones are always filled in order
        if orders_placed // n <= generated:
            raise Conflict(
                "No unrewarded order milestone has been reached.",
                {"orders_placed": orders_placed, "coupons_generated": generated,
                 "next_milestone_at_order": (generated + 1) * n},
                code="NO_ELIGIBLE_MILESTONE",
            )
        milestone = generated + 1
        coupon = {
            "_id": f"SAVE{percent}-{secrets.token_hex(4).upper()}",
            "milestone": milestone,
            "unlocked_at_order_count": milestone * n,
            "percent_off": percent,  # frozen at generation; later config changes don't alter it
            "status": "available",
            "created_at": datetime.now(timezone.utc),
            "redeemed_order_id": None,
            "redeemed_at": None,
        }
        try:
            db.coupons.insert_one(coupon)
            return coupon
        except DuplicateKeyError:
            continue  # a concurrent call took this milestone; re-evaluate eligibility
    raise Conflict("Coupon generation is contended; retry the request.", {},
                   code="COUPON_GENERATION_CONTENDED")


def list_coupons() -> list[dict]:
    return list(get_db().coupons.find().sort("milestone", 1))
