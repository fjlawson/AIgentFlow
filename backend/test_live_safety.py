
import unittest
from unittest.mock import patch
from fastapi import HTTPException

import polymarket


class TestLiveSafety(unittest.TestCase):

    @patch("polymarket.orders_today", return_value=2)
    def test_live_order_count(self, count):
        self.assertEqual(
            polymarket.live_orders_today("user-1", "team-1"), 2
        )
        count.assert_called_once_with("user-1", "team-1", "live")

    @patch("polymarket.live_orders_today", return_value=0)
    def test_daily_cap_not_reached(self, count):
        polymarket.enforce_live_daily_cap("user-1", "team-1", 1)

    @patch("polymarket.live_orders_today", return_value=1)
    def test_daily_cap_reached(self, count):
        with self.assertRaises(HTTPException) as error:
            polymarket.enforce_live_daily_cap("user-1", "team-1", 1)

        self.assertEqual(error.exception.status_code, 403)

    def test_zero_daily_cap(self):
        with self.assertRaises(HTTPException) as error:
            polymarket.enforce_live_daily_cap("user-1", "team-1", 0)

        self.assertEqual(error.exception.status_code, 403)

    def test_invalid_daily_cap(self):
        with self.assertRaises(HTTPException) as error:
            polymarket.enforce_live_daily_cap("user-1", "team-1", -1)

        self.assertEqual(error.exception.status_code, 400)

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_available_live_cash(self, request, credentials):
        request.return_value = {
            "balances": [
                {"currency": "USD", "buyingPower": "25.50"}
            ]
        }

        self.assertEqual(
            polymarket.live_available_cash("user-1"), 25.50
        )

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_zero_live_cash(self, request, credentials):
        request.return_value = {
            "balances": [
                {"currency": "USD", "buyingPower": "0"}
            ]
        }

        self.assertEqual(
            polymarket.live_available_cash("user-1"), 0
        )

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_invalid_live_cash(self, request, credentials):
        for value in ["invalid", "-10", "NaN", "Infinity"]:
            with self.subTest(value=value):
                request.return_value = {
                    "balances": [
                        {"currency": "USD", "buyingPower": value}
                    ]
                }

                with self.assertRaises(HTTPException):
                    polymarket.live_available_cash("user-1")

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_missing_live_balance(self, request, credentials):
        request.return_value = {"balances": []}

        with self.assertRaises(HTTPException):
            polymarket.live_available_cash("user-1")

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_live_balance_api_failure(self, request, credentials):
        request.side_effect = HTTPException(
            status_code=502,
            detail="Exchange unavailable"
        )

        with self.assertRaises(HTTPException):
            polymarket.live_available_cash("user-1")
    
    @patch("polymarket.get_mode", return_value="live")
    @patch("polymarket.get_market")
    @patch("polymarket.live_available_cash", return_value=0.10)
    @patch("polymarket.signed_request")
    def test_insufficient_live_funds(
        self, request, cash, market, mode
    ):
        market.return_value = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        with self.assertRaises(HTTPException) as error:
            polymarket.place_order(
                user_id="user-1",
                slug="test-market",
                outcome="yes",
                quantity=1,
                limit_price=0.50
            )

        self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(
            error.exception.detail,
            "Insufficient available live funds"
        )
        request.assert_not_called()

    @patch("polymarket.get_mode", return_value="live")
    @patch("polymarket.get_market")
    @patch("polymarket.live_available_cash", return_value=50)
    @patch("polymarket.has_stake", return_value=True)
    @patch("polymarket.signed_request")
    def test_duplicate_live_order(
        self, request, stake, cash, market, mode
    ):
        market.return_value = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        with self.assertRaises(HTTPException) as error:
            polymarket.place_order(
                user_id="user-1",
                slug="test-market",
                outcome="yes",
                quantity=1,
                limit_price=0.50
            )

        self.assertEqual(error.exception.status_code, 400)
        request.assert_not_called()

    @patch("polymarket.get_mode", return_value="live")
    @patch("polymarket.get_market")
    @patch("polymarket.signed_request")
    def test_live_order_cost_cap(self, request, market, mode):
        market.return_value = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        with self.assertRaises(HTTPException) as error:
            polymarket.place_order(
                user_id="user-1",
                slug="test-market",
                outcome="yes",
                quantity=30,
                limit_price=0.50
            )

        self.assertEqual(error.exception.status_code, 400)
        request.assert_not_called()

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_valid_order_preview(self, request, credentials):
        request.return_value = {
            "order": {"quantity": 1}
        }

        body = {"quantity": 1}

        result = polymarket.preview_live_order(
            "user-1", body
        )

        self.assertEqual(result["quantity"], 1)

        request.assert_called_once_with(
            credentials.return_value,
            "POST",
            "/v1/order/preview",
            body={"request": body}
        )

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_invalid_order_preview(self, request, credentials):
        request.return_value = {}

        with self.assertRaises(HTTPException):
            polymarket.preview_live_order("user-1", {})

    @patch("polymarket.find_credentials")
    @patch("polymarket.signed_request")
    def test_preview_api_failure(self, request, credentials):
        request.side_effect = HTTPException(
            status_code=502,
            detail="Exchange unavailable"
        )

        with self.assertRaises(HTTPException):
            polymarket.preview_live_order("user-1", {})

    @patch("polymarket.get_mode", return_value="live")
    @patch("polymarket.get_market")
    @patch("polymarket.live_available_cash", return_value=0.51)
    @patch("polymarket.signed_request")
    def test_insufficient_funds_with_fees(
        self, request, cash, market, mode
    ):
        market.return_value = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        with self.assertRaises(HTTPException) as error:
            polymarket.place_order(
                user_id="user-1",
                slug="test-market",
                outcome="yes",
                quantity=1,
                limit_price=0.50
            )

        self.assertEqual(
            error.exception.detail,
            "Insufficient available live funds"
        )
        request.assert_not_called()

    @patch("polymarket.get_mode", return_value="live")
    @patch("polymarket.get_market")
    @patch("polymarket.signed_request")
    def test_order_cap_includes_fees(
        self, request, market, mode
    ):
        market.return_value = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        with self.assertRaises(HTTPException) as error:
            polymarket.place_order(
                user_id="user-1",
                slug="test-market",
                outcome="yes",
                quantity=20,
                limit_price=0.50
            )

        self.assertEqual(error.exception.status_code, 400)
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
