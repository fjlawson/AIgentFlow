
import unittest
from unittest.mock import patch
from fastapi import HTTPException

import polymarket


class TestLiveReconciliation(unittest.TestCase):

    def setUp(self):
        for name, target in [
            ("mode", "get_mode"),
            ("market", "get_market"),
            ("cash", "live_available_cash"),
            ("stake", "has_stake"),
            ("guard", "ensure_no_unconfirmed_live_orders"),
            ("credentials", "find_credentials"),
            ("request", "signed_request"),
            ("db", "get_admin_client")
        ]:
            patcher = patch(f"polymarket.{target}")
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

        self.mode.return_value = "live"
        self.cash.return_value = 50
        self.stake.return_value = False

        self.market.return_value = {
            "status": "MARKET_STATUS_OPEN",
            "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 1
        }

        self.table = self.db.return_value.table.return_value

        self.table.insert.return_value.execute.return_value.data = [
            {"id": "pending-order"}
        ]

    def submit(self):
        return polymarket.place_order(
            user_id="test-user",
            slug="test-market",
            outcome="yes",
            quantity=1,
            limit_price=0.50
        )

    def test_pending_order_blocks_submission(self):
        self.guard.side_effect = HTTPException(
            status_code=409,
            detail="Previous order awaiting confirmation"
        )

        with self.assertRaises(HTTPException):
            self.submit()

        self.request.assert_not_called()
        self.table.insert.assert_not_called()

    def test_submission_timeout(self):
        def fail_submission(*args, **kwargs):
            self.table.insert.assert_called_once()
            raise HTTPException(
                status_code=502,
                detail="Exchange unavailable"
            )

        self.request.side_effect = fail_submission

        with self.assertRaises(HTTPException) as error:
            self.submit()

        self.assertIn(
            "Reconciliation required",
            error.exception.detail
        )

        pending = self.table.insert.call_args.args[0]

        self.assertEqual(pending["status"], "open")
        self.assertIsNone(pending["exchange_order_id"])
        self.table.update.assert_not_called()

    def test_missing_exchange_id(self):
        self.request.return_value = {}

        with self.assertRaises(HTTPException):
            self.submit()

        self.table.insert.assert_called_once()
        self.table.update.assert_not_called()

    def test_confirmation_saved_before_status_failure(self):
        self.request.side_effect = [
            {"id": "exchange-order-1"},
            HTTPException(
                status_code=502,
                detail="Status unavailable"
            )
        ]

        saved = {
            "id": "pending-order",
            "exchange_order_id": "exchange-order-1",
            "status": "open"
        }

        self.table.update.return_value.eq.return_value.eq \
            .return_value.execute.return_value.data = [saved]

        result = self.submit()

        self.assertEqual(result, saved)

        self.table.update.assert_called_once_with({
            "exchange_order_id": "exchange-order-1"
        })


if __name__ == "__main__":
    unittest.main()
