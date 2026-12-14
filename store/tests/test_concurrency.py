"""Competing and repeated operations: the core reliability guarantees."""
from store.tests.base import StoreTestCase

LIMITED = "desk-mat-limited"  # stock 3


class ConcurrentCheckoutTests(StoreTestCase):
    def test_concurrent_checkouts_never_oversell(self):
        carts = [self.new_cart((LIMITED, 1)) for _ in range(8)]
        responses = self.run_concurrently(
            [lambda c, cid=cid: self.checkout(cid, client=c) for cid in carts])

        statuses = sorted(r.status_code for r in responses)
        self.assertEqual(statuses.count(201), 3)
        self.assertEqual(statuses.count(409), 5)
        for r in responses:
            if r.status_code == 409:
                self.assertEqual(self.error_code(r), "INSUFFICIENT_STOCK")
        self.assertEqual(self.stock(LIMITED), 0)
        self.assertEqual(self.db.orders.count_documents({}), 3)
        # Losing carts were rolled back to open, not left half-checked-out.
        self.assertEqual(self.db.carts.count_documents({"status": "open"}), 5)

    def test_repeated_checkout_of_same_cart_creates_exactly_one_order(self):
        cart_id = self.new_cart((LIMITED, 2), ("cable", 1))
        responses = self.run_concurrently(
            [lambda c: self.checkout(cart_id, client=c) for _ in range(6)])

        self.assertEqual(sorted(r.status_code for r in responses), [200] * 5 + [201])
        self.assertEqual(len({r.json()["id"] for r in responses}), 1)
        self.assertEqual(self.db.orders.count_documents({}), 1)
        self.assertEqual(self.stock(LIMITED), 1)  # charged once, not six times
        # A later retry (e.g. after a client timeout) still replays the same order.
        replay = self.checkout(cart_id)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay["Idempotent-Replayed"], "true")
        self.assertEqual(replay.json()["id"], responses[0].json()["id"])

    def test_coupon_redeemed_by_exactly_one_of_concurrent_checkouts(self):
        for _ in range(2):  # reach milestone 1 (n=2 in tests)
            self.assertEqual(self.checkout(self.new_cart(("cable", 1))).status_code, 201)
        code = self.client.post("/api/admin/coupons/generate").json()["code"]

        carts = [self.new_cart(("mouse", 1)) for _ in range(5)]
        mouse_before = self.stock("mouse")
        responses = self.run_concurrently(
            [lambda c, cid=cid: self.checkout(cid, coupon=code, client=c) for cid in carts])

        winners = [r for r in responses if r.status_code == 201]
        losers = [r for r in responses if r.status_code != 201]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].json()["discount_cents"], 259)  # floor(2599 * 10%)
        self.assertTrue(all(self.error_code(r) == "COUPON_ALREADY_REDEEMED" for r in losers))
        # Failed checkouts did not consume inventory.
        self.assertEqual(self.stock("mouse"), mouse_before - 1)
        coupon = self.db.coupons.find_one({"_id": code})
        self.assertEqual((coupon["status"], coupon["redeemed_order_id"]),
                         ("redeemed", winners[0].json()["id"]))

    def test_concurrent_admin_generation_creates_one_coupon_per_milestone(self):
        for _ in range(2):
            self.checkout(self.new_cart(("cable", 1)))
        responses = self.run_concurrently(
            [lambda c: c.post("/api/admin/coupons/generate") for _ in range(6)])

        self.assertEqual(sorted(r.status_code for r in responses), [201] + [409] * 5)
        self.assertEqual(self.db.coupons.count_documents({}), 1)
