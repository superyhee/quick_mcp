import unittest

from stats import total


class TestStats(unittest.TestCase):
    def test_total(self):
        self.assertEqual(total([1, 2, 3.5]), 6.5)


if __name__ == "__main__":
    unittest.main()
