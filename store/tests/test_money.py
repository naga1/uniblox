from django.test import SimpleTestCase

from store.money import apply_discount, percent_discount


class MoneyTests(SimpleTestCase):
    def test_discount_rounds_down_to_whole_cents(self):
        self.assertEqual(percent_discount(999, 10), 99)      # 99.9 -> 99
        self.assertEqual(percent_discount(1999 * 3, 15), 899)  # 899.55 -> 899

    def test_total_never_negative(self):
        self.assertEqual(apply_discount(500, percent_discount(500, 100)), 0)
        self.assertEqual(apply_discount(500, 700), 0)

    def test_rejects_out_of_range_percent(self):
        with self.assertRaises(ValueError):
            percent_discount(100, 101)
