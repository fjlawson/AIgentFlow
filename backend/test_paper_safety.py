
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import polymarket


class TestPaperSafety(unittest.TestCase):

    def test_live_trading_blocked(self):
        with (
            patch.object(polymarket, "get_mode", return_value="live"),
            patch.object(polymarket, "signed_request") as signed
        ):
            with self.assertRaises(HTTPException) as error:
                polymarket.place_order(
                    user_id="test-user",
                    slug="test-market",
                    outcome="yes",
                    quantity=5,
                    limit_price=0.50,
                    paper_only=True
                )

            self.assertEqual(error.exception.status_code, 403)
            signed.assert_not_called()

    def test_order_cap(self):
        market = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        with (
            patch.object(polymarket, "get_mode", return_value="paper"),
            patch.object(polymarket, "get_market", return_value=market)
        ):
            with self.assertRaises(HTTPException) as error:
                polymarket.place_order(
                    user_id="test-user",
                    slug="test-market",
                    outcome="yes",
                    quantity=30,
                    limit_price=0.50,
                    paper_only=True
                )

            self.assertEqual(error.exception.status_code, 400)

    def test_successful_paper_order(self):
        market = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        book = {
            "bids": [{"price": 0.49, "qty": 100}],
            "offers": [{"price": 0.50, "qty": 100}]
        }

        with (
            patch.object(polymarket, "get_mode", return_value="paper"),
            patch.object(polymarket, "get_market", return_value=market),
            patch.object(polymarket, "has_stake", return_value=False),
            patch.object(polymarket, "fetch_book", return_value=book),
            patch.object(polymarket, "market_data_creds", return_value=None),
            patch.object(polymarket, "get_admin_client") as db,
            patch.object(polymarket, "paper_available_cash", return_value=50.0),
            patch.object(polymarket, "signed_request") as signed
        ):
            insert = db.return_value.table.return_value.insert
            insert.return_value.execute.return_value.data = [
                {"id": "test-paper-order"}
            ]

            polymarket.place_order(
                user_id="test-user",
                slug="test-market",
                outcome="yes",
                quantity=5,
                limit_price=0.50,
                paper_only=True
            )

            row = insert.call_args.args[0]

            self.assertEqual(row["mode"], "paper")
            self.assertEqual(row["status"], "filled")
            self.assertEqual(row["filled_quantity"], 5)
            self.assertEqual(row["avg_fill_price"], 0.50)
            signed.assert_not_called()

    def test_insufficient_paper_funds(self):
        market = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        with (
            patch.object(polymarket, "get_mode", return_value="paper"),
            patch.object(polymarket, "get_market", return_value=market),
            patch.object(polymarket, "paper_available_cash", return_value=2.0),
            patch.object(polymarket, "get_admin_client") as db,
            patch.object(polymarket, "signed_request") as signed
        ):
            with self.assertRaises(HTTPException) as error:
                polymarket.place_order(
                    user_id="test-user",
                    slug="test-market",
                    outcome="yes",
                    quantity=10,
                    limit_price=0.50,
                    paper_only=True
                )

            self.assertEqual(error.exception.status_code, 400)
            self.assertEqual(
                error.exception.detail,
                "Insufficient available paper funds"
            )
            db.assert_not_called()
            signed.assert_not_called()

    def test_available_cash_calculation(self):
        orders = [
            {
                "quantity": 10,
                "filled_quantity": 4,
                "limit_price": 0.50
            },
            {
                "quantity": 8,
                "filled_quantity": 0,
                "limit_price": 0.25
            }
        ]

        with (
            patch.object(polymarket, "get_paper_cash", return_value=50.0),
            patch.object(polymarket, "paper_positions", return_value=({}, 12.50)),
            patch.object(polymarket, "get_admin_client") as db
        ):
            query = db.return_value.table.return_value
            query.select.return_value.eq.return_value.eq.return_value.in_.return_value.execute.return_value.data = orders

            balance = polymarket.paper_available_cash("test-user")

            self.assertEqual(balance, 32.50)
    def test_daily_order_count(self):
        with patch.object(polymarket, "get_admin_client") as db:
            query = db.return_value.table.return_value

            query.select.return_value = query
            query.eq.return_value = query
            query.gt.return_value = query
            query.neq.return_value = query
            query.gte.return_value = query
            query.execute.return_value.count = 3

            count = polymarket.paper_orders_today(
                "test-user",
                "test-team"
            )

            self.assertEqual(count, 3)
            query.eq.assert_any_call("user_id", "test-user")
            query.eq.assert_any_call("team_id", "test-team")
            query.eq.assert_any_call("mode", "paper")
            query.gt.assert_called_once_with("quantity", 0)
            query.neq.assert_called_once_with("status", "rejected")
            query.gte.assert_called_once()
    def test_zero_daily_cap(self):
        with patch.object(polymarket, "paper_orders_today") as count:
            with self.assertRaises(HTTPException) as error:
                polymarket.enforce_paper_daily_cap(
                    "test-user", "test-team", 0
                )

            self.assertEqual(error.exception.status_code, 403)
            count.assert_not_called()

    def test_daily_cap_reached(self):
        with patch.object(
            polymarket, "paper_orders_today", return_value=5
        ):
            with self.assertRaises(HTTPException) as error:
                polymarket.enforce_paper_daily_cap(
                    "test-user", "test-team", 5
                )

            self.assertEqual(error.exception.status_code, 403)
            self.assertEqual(
                error.exception.detail,
                "Daily trade cap reached"
            )

    def test_daily_cap_not_reached(self):
        with patch.object(
            polymarket, "paper_orders_today", return_value=3
        ):
            polymarket.enforce_paper_daily_cap(
                "test-user", "test-team", 5
            )

    def test_invalid_daily_cap(self):
        for cap in [-1, 201, 2.5, True]:
            with self.subTest(cap=cap):
                with self.assertRaises(HTTPException) as error:
                    polymarket.enforce_paper_daily_cap(
                        "test-user", "test-team", cap
                    )

                self.assertEqual(error.exception.status_code, 400)

if __name__ == "__main__":
    unittest.main()
