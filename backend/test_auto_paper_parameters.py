import unittest
import polymarket


class TestAutoPaperParameters(unittest.TestCase):

    def setUp(self):
        self.snapshot = {
            "market": {
                "minimum_quantity": 0.01
            },
            "order_book": {
                "bids": [
                    {"price": 0.59, "qty": 100}
                ],
                "offers": [
                    {"price": 0.60, "qty": 100}
                ]
            }
        }

    def test_yes_order(self):
        result = polymarket.get_paper_order_parameters(
            self.snapshot, "YES"
        )

        self.assertAlmostEqual(result["quantity"], 8.06)
        self.assertAlmostEqual(result["limit_price"], 0.62)

    def test_no_order(self):
        result = polymarket.get_paper_order_parameters(
            self.snapshot, "NO"
        )

        self.assertAlmostEqual(result["quantity"], 11.62)
        self.assertAlmostEqual(result["limit_price"], 0.43)

    def test_no_trade(self):
        result = polymarket.get_paper_order_parameters(
            self.snapshot, "NO_TRADE"
        )

        self.assertIsNone(result)

    def test_missing_liquidity(self):
        self.snapshot["order_book"]["offers"] = []

        result = polymarket.get_paper_order_parameters(
            self.snapshot, "YES"
        )

        self.assertIsNone(result)

    def test_minimum_quantity(self):
        self.snapshot["market"]["minimum_quantity"] = 10

        result = polymarket.get_paper_order_parameters(
            self.snapshot, "YES"
        )

        self.assertIsNone(result)

    def test_whole_shares_when_minimum_is_one(self):
        self.snapshot["market"]["minimum_quantity"] = 1

        result = polymarket.get_paper_order_parameters(
            self.snapshot, "YES"
        )

        self.assertEqual(result["quantity"], 8)

    def test_limit_is_capped(self):
        self.snapshot["order_book"]["offers"] = [
            {"price": 0.98, "qty": 100}
        ]

        result = polymarket.get_paper_order_parameters(
            self.snapshot, "YES"
        )

        self.assertAlmostEqual(result["limit_price"], 0.99)

    def test_book_too_thin(self):
        self.snapshot["order_book"]["offers"] = [
            {"price": 0.60, "qty": 3}
        ]

        result = polymarket.get_paper_order_parameters(
            self.snapshot, "YES"
        )

        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()