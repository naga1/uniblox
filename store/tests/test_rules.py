"""Business rules and error contracts under sequential (but non-happy-path) use."""
from store.tests.base import StoreTestCase


class CartValidationTests(StoreTestCase):
    def test_invalid_items_never_enter_cart(self):
        cart_id = self.new_cart()
        bad = [
            ({"product_id": "nope", "quantity": 1}, 422, "PRODUCT_NOT_FOUND"),
            ({"product_id": "cable", "quantity": 0}, 400, "VALIDATION_ERROR"),
            ({"product_id": "cable", "quantity": -2}, 400, "VALIDATION_ERROR"),
            ({"product_id": "cable", "quantity": "2"}, 400, "VALIDATION_ERROR"),
            ({"product_id": "cable", "quantity": 1.5}, 400, "VALIDATION_ERROR"),
            ({"product_id": "cable", "quantity": True}, 400, "VALIDATION_ERROR"),
            ({"product_id": "desk-mat-limited", "quantity": 4}, 409, "INSUFFICIENT_STOCK"),
        ]
        for body, status, code in bad:
            r = self.client.post(f"/api/carts/{cart_id}/items", body, format="json")
            self.assertEqual((r.status_code, self.error_code(r)), (status, code), body)
        self.assertEqual(self.client.get(f"/api/carts/{cart_id}").json()["items"], [])

    def test_accumulated_quantity_is_capped(self):
        cart_id = self.new_cart(("cable", 150))
        self.db.products.update_one({"_id": "cable"}, {"$set": {"stock": 5000}})
        self.client.post(f"/api/carts/{cart_id}/items", {"product_id": "cable", "quantity": 800},
                         format="json")
        r = self.client.post(f"/api/carts/{cart_id}/items",
                             {"product_id": "cable", "quantity": 100}, format="json")
        self.assertEqual((r.status_code, self.error_code(r)), (400, "VALIDATION_ERROR"))
        self.assertEqual(self.client.get(f"/api/carts/{cart_id}").json()["items"][0]["quantity"], 950)

    def test_unknown_route_uses_error_envelope(self):
        r = self.client.get("/api/nope")
        self.assertEqual((r.status_code, self.error_code(r)), (404, "ROUTE_NOT_FOUND"))

    def test_quantities_accumulate_update_and_remove(self):
        cart_id = self.new_cart(("cable", 2), ("cable", 3), ("mouse", 1))
        cart = self.client.get(f"/api/carts/{cart_id}").json()
        self.assertEqual({i["product_id"]: i["quantity"] for i in cart["items"]},
                         {"cable": 5, "mouse": 1})
        self.assertEqual(cart["subtotal_cents"], 5 * 999 + 2599)

        # PUT is an idempotent absolute set: repeating it changes nothing further.
        for _ in range(2):
            r = self.client.put(f"/api/carts/{cart_id}/items/cable", {"quantity": 1}, format="json")
        self.assertEqual(r.json()["subtotal_cents"], 999 + 2599)
        r = self.client.delete(f"/api/carts/{cart_id}/items/mouse")
        self.assertEqual([i["product_id"] for i in r.json()["items"]], ["cable"])
        r = self.client.delete(f"/api/carts/{cart_id}/items/mouse")
        self.assertEqual((r.status_code, self.error_code(r)), (404, "CART_ITEM_NOT_FOUND"))

    def test_checked_out_cart_is_frozen(self):
        cart_id = self.new_cart(("cable", 1))
        self.assertEqual(self.checkout(cart_id).status_code, 201)
        r = self.client.post(f"/api/carts/{cart_id}/items",
                             {"product_id": "mouse", "quantity": 1}, format="json")
        self.assertEqual((r.status_code, self.error_code(r)), (409, "CART_ALREADY_CHECKED_OUT"))

    def test_unknown_resources_and_empty_cart(self):
        self.assertEqual(self.error_code(self.client.get("/api/carts/missing")), "CART_NOT_FOUND")
        self.assertEqual(self.error_code(self.checkout("missing")), "CART_NOT_FOUND")
        self.assertEqual(self.error_code(self.client.get("/api/orders/missing")), "ORDER_NOT_FOUND")
        r = self.checkout(self.new_cart())
        self.assertEqual((r.status_code, self.error_code(r)), (422, "EMPTY_CART"))


class CheckoutRuleTests(StoreTestCase):
    def test_order_snapshot_survives_catalog_changes(self):
        cart_id = self.new_cart(("monitor", 1))
        # Price changes between add-to-cart and checkout: checkout uses the current price.
        self.db.products.update_one({"_id": "monitor"}, {"$set": {"price_cents": 19999}})
        order = self.checkout(cart_id).json()
        self.assertEqual(order["lines"][0]["unit_price_cents"], 19999)
        # Later catalog changes do not rewrite history.
        self.db.products.update_one({"_id": "monitor"},
                                    {"$set": {"price_cents": 1, "name": "Renamed"}})
        stored = self.client.get(f"/api/orders/{order['id']}").json()
        self.assertEqual(stored["lines"][0]["unit_price_cents"], 19999)
        self.assertEqual(stored["lines"][0]["name"], "27-inch Monitor")
        self.assertEqual(stored["total_cents"], 19999)

    def test_stock_drop_after_add_fails_checkout_cleanly(self):
        cart_id = self.new_cart(("desk-mat-limited", 3), ("cable", 1))
        self.db.products.update_one({"_id": "desk-mat-limited"}, {"$set": {"stock": 1}})
        r = self.checkout(cart_id)
        self.assertEqual((r.status_code, self.error_code(r)), (409, "INSUFFICIENT_STOCK"))
        self.assertEqual(r.json()["error"]["details"]["items"],
                         [{"product_id": "desk-mat-limited", "requested": 3, "available": 1}])
        self.assertEqual(self.stock("cable"), 200)  # no partial decrement
        self.assertEqual(self.client.get(f"/api/carts/{cart_id}").json()["status"], "open")

    def test_failed_checkout_does_not_consume_coupon(self):
        for _ in range(2):
            self.checkout(self.new_cart(("cable", 1)))
        code = self.client.post("/api/admin/coupons/generate").json()["code"]
        cart_id = self.new_cart(("desk-mat-limited", 3))
        self.db.products.update_one({"_id": "desk-mat-limited"}, {"$set": {"stock": 0}})

        r = self.checkout(cart_id, coupon=code)
        self.assertEqual(self.error_code(r), "INSUFFICIENT_STOCK")
        self.assertEqual(self.db.coupons.find_one({"_id": code})["status"], "available")

        # The same coupon still works on a checkout that succeeds (codes are case-insensitive).
        r = self.checkout(self.new_cart(("cable", 1)), coupon=code.lower())
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["total_cents"], 999 - 99)

    def test_retry_with_different_coupon_is_a_conflict_not_a_replay(self):
        cart_id = self.new_cart(("cable", 1))
        first = self.checkout(cart_id).json()
        r = self.checkout(cart_id, coupon="SAVE10-ANY")
        self.assertEqual((r.status_code, self.error_code(r)), (409, "CART_ALREADY_CHECKED_OUT"))
        self.assertEqual(r.json()["error"]["details"]["order_id"], first["id"])

    def test_unknown_coupon(self):
        r = self.checkout(self.new_cart(("cable", 1)), coupon="NOPE")
        self.assertEqual((r.status_code, self.error_code(r)), (422, "COUPON_NOT_FOUND"))
        self.assertEqual(self.db.orders.count_documents({}), 0)


class CouponMilestoneTests(StoreTestCase):
    def test_one_coupon_per_reached_milestone(self):
        gen = lambda: self.client.post("/api/admin/coupons/generate")  # noqa: E731
        self.checkout(self.new_cart(("cable", 1)))
        r = gen()
        self.assertEqual((r.status_code, self.error_code(r)), (409, "NO_ELIGIBLE_MILESTONE"))
        self.assertEqual(r.json()["error"]["details"]["next_milestone_at_order"], 2)

        for _ in range(3):  # 4 orders total -> milestones 1 and 2 reached
            self.checkout(self.new_cart(("cable", 1)))
        first, second, third = gen(), gen(), gen()
        self.assertEqual([first.status_code, second.status_code, third.status_code], [201, 201, 409])
        self.assertEqual([first.json()["milestone"], second.json()["milestone"]], [1, 2])


class ReportTests(StoreTestCase):
    def test_report_reconciles_with_orders_and_coupons_and_is_read_only(self):
        self.checkout(self.new_cart(("keyboard", 1), ("cable", 3)))
        self.checkout(self.new_cart(("monitor", 1)))
        code = self.client.post("/api/admin/coupons/generate").json()["code"]
        self.client.post("/api/admin/coupons/generate")  # not eligible: must change nothing
        self.checkout(self.new_cart(("headset", 1)), coupon=code)
        self.checkout(self.new_cart(("cable", 1)), coupon=code)  # fails: coupon already used
        mat_cart = self.new_cart(("desk-mat-limited", 3))
        self.db.products.update_one({"_id": "desk-mat-limited"}, {"$set": {"stock": 2}})
        self.checkout(mat_cart)                                  # fails: not enough stock

        # Reconcile against orders as the API returns them.
        order_ids = [o["_id"] for o in self.db.orders.find({}, {"_id": 1})]
        orders = [self.client.get(f"/api/orders/{oid}").json() for oid in order_ids]
        report = self.client.get("/api/admin/report").json()

        self.assertEqual(report["total_orders"], len(orders))
        self.assertEqual(report["gross_revenue_cents"], sum(o["subtotal_cents"] for o in orders))
        self.assertEqual(report["total_discount_cents"], sum(o["discount_cents"] for o in orders))
        self.assertEqual(report["total_discount_cents"], 1499)  # floor(14999 * 10%)
        self.assertEqual(report["net_revenue_cents"], sum(o["total_cents"] for o in orders))
        self.assertEqual(report["coupons"], {"generated": 1, "available": 0, "redeemed": 1})
        self.assertEqual({p["product_id"]: p["quantity_sold"] for p in report["products"]},
                         {"cable": 3, "headset": 1, "keyboard": 1, "monitor": 1})

        # Repeated reads are identical and mutate nothing.
        self.assertEqual(self.client.get("/api/admin/report").json(), report)
        self.assertEqual(self.db.orders.count_documents({}), 3)
