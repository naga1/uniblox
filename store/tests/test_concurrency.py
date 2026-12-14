"""Competing and repeated operations: the core reliability guarantees."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from rest_framework.test import APIClient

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


class ConcurrentCartEditTests(StoreTestCase):
    def test_concurrent_adds_never_lose_an_update(self):
        cart_id = self.new_cart()
        responses = self.run_concurrently([
            lambda c: c.post(f"/api/carts/{cart_id}/items",
                             {"product_id": "cable", "quantity": 1}, format="json")
            for _ in range(4)])
        # Some adds may give up with 409 after repeated lost races, but every add that
        # reported success must be reflected: no silent lost update.
        succeeded = sum(r.status_code == 200 for r in responses)
        self.assertTrue(all(r.status_code in (200, 409) for r in responses))
        self.assertGreaterEqual(succeeded, 1)
        cart = self.client.get(f"/api/carts/{cart_id}").json()
        self.assertEqual(cart["items"][0]["quantity"], succeeded)

    def test_edit_racing_checkout_never_splits_cart_and_order(self):
        for _ in range(3):
            cart_id = self.new_cart(("cable", 1))
            edit, checkout = self.run_concurrently([
                lambda c: c.put(f"/api/carts/{cart_id}/items/mouse", {"quantity": 2}, format="json"),
                lambda c: self.checkout(cart_id, client=c),
            ])
            self.assertEqual(checkout.status_code, 201)
            self.assertIn(edit.status_code, (200, 409))
            # Whichever won, the order contains exactly the cart's final contents:
            # an edit either landed before checkout (included) or was rejected.
            stored = self.db.carts.find_one({"_id": cart_id})
            self.assertEqual({i["product_id"]: i["quantity"] for i in stored["items"]},
                             {l["product_id"]: l["quantity"] for l in checkout.json()["lines"]})
            if edit.status_code == 409:
                self.assertEqual(edit.json()["error"]["code"], "CART_ALREADY_CHECKED_OUT")


class ConcurrentReportTests(StoreTestCase):
    def test_reports_taken_during_checkouts_are_internally_consistent(self):
        """Every report must reflect one instant: a coupon counted as redeemed must have
        its order's discount in revenue, and vice versa. Reading orders and coupons at
        different moments while checkouts commit would break these equalities."""
        coupons = []
        for _ in range(3):
            for _ in range(2):  # n=2 in tests
                self.checkout(self.new_cart(("cable", 1)))
            coupons.append(self.client.post("/api/admin/coupons/generate").json()["code"])
        mouse_discount = 259  # floor(2599 * 10%); each coupon checkout buys exactly 1 mouse

        coupon_carts = [(self.new_cart(("mouse", 1)), code) for code in coupons]
        plain_carts = [self.new_cart(("cable", 1)) for _ in range(3)]
        done = Event()
        reports = []

        def reporter(client):
            while not done.is_set():
                reports.append(client.get("/api/admin/report").json())
            reports.append(client.get("/api/admin/report").json())
            return None

        def buyer(cart_id, code=None):
            def run(client):
                return self.checkout(cart_id, coupon=code, client=client)
            return run

        buyers = [buyer(c, code) for c, code in coupon_carts] + [buyer(c) for c in plain_carts]

        def buyers_then_stop(client):
            try:
                with ThreadPoolExecutor(max_workers=len(buyers)) as pool:
                    return list(pool.map(lambda fn: fn(APIClient()), buyers))
            finally:
                done.set()

        _, results = self.run_concurrently([reporter, buyers_then_stop])
        self.assertTrue(all(r.status_code == 201 for r in results))
        self.assertGreater(len(reports), 1)

        for report in reports:
            redeemed = report["coupons"]["redeemed"]
            self.assertEqual(report["total_discount_cents"], redeemed * mouse_discount, report)
            self.assertEqual(report["coupons"]["generated"], 3)
            self.assertEqual(report["coupons"]["available"] + redeemed, 3)
            self.assertEqual(report["net_revenue_cents"],
                             report["gross_revenue_cents"] - report["total_discount_cents"])
            self.assertEqual(report["gross_revenue_cents"],
                             sum(p["gross_revenue_cents"] for p in report["products"]))
            # Every order in this test is a single unit.
            self.assertEqual(report["total_orders"],
                             sum(p["quantity_sold"] for p in report["products"]))
        final = reports[-1]
        self.assertEqual((final["total_orders"], final["coupons"]["redeemed"]), (12, 3))
