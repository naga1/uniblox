from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient

from store.db import get_db
from store.seed import seed

TEST_DB = f"{settings.MONGODB_DB}_test"


@override_settings(MONGODB_DB=TEST_DB, COUPON_NTH_ORDER=2, COUPON_DISCOUNT_PERCENT=10)
class StoreTestCase(SimpleTestCase):
    """Runs against a real MongoDB (the Atlas cluster in .env, database `<name>_test`),
    because the invariants under test live in Mongo transactions and indexes that an
    in-memory fake would not reproduce."""

    def setUp(self):
        self.db = get_db()
        seed(self.db, reset=True)
        self.client = APIClient()

    # --- helpers -----------------------------------------------------------------
    def new_cart(self, *lines):
        cart_id = self.client.post("/api/carts").json()["id"]
        for product_id, qty in lines:
            r = self.client.post(f"/api/carts/{cart_id}/items",
                                 {"product_id": product_id, "quantity": qty}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
        return cart_id

    def checkout(self, cart_id, coupon=None, client=None):
        body = {"coupon_code": coupon} if coupon else {}
        return (client or self.client).post(f"/api/carts/{cart_id}/checkout", body, format="json")

    def stock(self, product_id):
        return self.db.products.find_one({"_id": product_id})["stock"]

    def run_concurrently(self, fns):
        """Start all callables at (nearly) the same instant, each with its own client."""
        barrier = Barrier(len(fns))

        def run(fn):
            barrier.wait()
            return fn(APIClient())

        with ThreadPoolExecutor(max_workers=len(fns)) as pool:
            return list(pool.map(run, fns))

    def error_code(self, response):
        return response.json()["error"]["code"]
