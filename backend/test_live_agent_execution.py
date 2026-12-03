
import unittest
from unittest.mock import patch

import agents


class TestLiveAgentExecution(unittest.TestCase):

    def setUp(self):
        for name, target in [
            ("guard", "agents.live_order_guard"),
            ("parameters", "agents.polymarket.get_paper_order_parameters"),
            ("validate", "agents.validate_crypto_paper_order"),
            ("order", "agents.polymarket.place_order")
        ]:
            patcher = patch(target)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

        self.parameters.return_value = {
            "quantity": 1,
            "limit_price": 0.50
        }

        self.validate.return_value = None
        self.order.return_value = {
            "id": "mock-order",
            "status": "filled"
        }

    def execute(self, stance="YES", duration="15m"):
        return agents.execute_live_decision(
            user_id="user-1",
            team_id="team-1",
            user_team_id="owned-team-1",
            team_name="Crypto 15-Minute Team",
            market_snapshot={
                "market": {"slug": "test-market"},
                "order_book": {}
            },
            final_stance=stance,
            team_duration=duration,
            confirmed=True
        )

    def test_live_yes(self):
        result = self.execute("YES")

        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["mode"], "live")
        self.assertEqual(
            self.order.call_args.kwargs["outcome"], "yes"
        )

    def test_live_no(self):
        result = self.execute("NO")

        self.assertEqual(result["status"], "submitted")
        self.assertEqual(
            self.order.call_args.kwargs["outcome"], "no"
        )

    def test_no_trade(self):
        result = self.execute("NO_TRADE")

        self.assertEqual(result["status"], "skipped")
        self.order.assert_not_called()

    def test_missing_parameters(self):
        self.parameters.return_value = None

        result = self.execute()

        self.assertEqual(
            result["reason"],
            "NO_SUITABLE_ORDER_PARAMETERS"
        )
        self.order.assert_not_called()

    def test_expired_market(self):
        self.validate.return_value = "WINDOW_EXPIRED"

        result = self.execute()

        self.assertEqual(result["reason"], "WINDOW_EXPIRED")
        self.order.assert_not_called()

    def test_unsupported_market(self):
        result = self.execute(duration=None)

        self.assertEqual(
            result["reason"], "LIVE_MARKET_NOT_SUPPORTED"
        )
        self.order.assert_not_called()

    def test_rejected_order(self):
        self.order.return_value = {"status": "rejected"}

        result = self.execute()

        self.assertEqual(result["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
