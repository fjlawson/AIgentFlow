import unittest
from unittest.mock import patch
from datetime import datetime, timezone, timedelta

from agents import validate_crypto_paper_order


class TestCryptoPaperValidation(unittest.TestCase):

    def setUp(self):
        self.market = {
            "status": "MARKET_STATUS_OPEN",
            "category": "crypto",
            "assetPriceTerms": {
                "horizon": "15m",
                "windowEnd": (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=5)
                ).isoformat()
            }
        }

        self.book = {
            "bids": [{"price": 0.59, "qty": 100}],
            "offers": [{"price": 0.60, "qty": 100}]
        }

    def validate(self):
        with patch(
            "agents.polymarket.get_market",
            return_value=self.market
        ), patch(
            "agents.polymarket.get_book",
            return_value=self.book
        ):
            return validate_crypto_paper_order(
                market_slug="synthetic-test",
                team_duration="15m",
                final_stance="YES",
                quantity=1,
                limit_price=0.60
            )

    def test_valid_order(self):
        self.assertIsNone(self.validate())

    def test_closed_market(self):
        self.market["status"] = "MARKET_STATUS_CLOSED"
        self.assertEqual(self.validate(), "MARKET_CLOSED")

    def test_wrong_duration(self):
        self.market["assetPriceTerms"]["horizon"] = "5m"
        self.assertEqual(self.validate(), "MARKET_MISMATCH")

    def test_invalid_window(self):
        self.market["assetPriceTerms"]["windowEnd"] = "invalid"
        self.assertEqual(self.validate(), "INVALID_WINDOW")

    def test_expired_window(self):
        self.market["assetPriceTerms"]["windowEnd"] = (
            datetime.now(timezone.utc)
            - timedelta(minutes=1)
        ).isoformat()

        self.assertEqual(self.validate(), "WINDOW_EXPIRED")

    def test_no_liquidity(self):
        self.book["offers"] = []
        self.assertEqual(self.validate(), "NO_LIQUIDITY")

    def test_price_changed(self):
        self.book["offers"][0]["price"] = 0.65
        self.assertEqual(self.validate(), "PRICE_CHANGED")

    def test_insufficient_liquidity(self):
        self.book["offers"][0]["qty"] = 0.5
        self.assertEqual(
            self.validate(),
            "INSUFFICIENT_LIQUIDITY"
        )


if __name__ == "__main__":
    unittest.main()