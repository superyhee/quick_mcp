import unittest

from shop import calc_total
from shop.checkout import checkout
from shop.report import summary


class TestShop(unittest.TestCase):
    def test_calc_total(self):
        self.assertEqual(calc_total([(10.0, 2), (5.0, 1)]), 25.0)

    def test_checkout_member(self):
        self.assertEqual(checkout([(100.0, 1)], member=True)["total"], 90.0)

    def test_summary(self):
        self.assertEqual(summary([[(1.0, 1)], [(2.0, 2)]]), "2 orders, total 5.00")


if __name__ == "__main__":
    unittest.main()
