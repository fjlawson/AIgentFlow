
import unittest
from unittest.mock import patch
from fastapi import HTTPException
import agents


class TestAgentExecution(unittest.TestCase):

    def setUp(self):
        self.ownership = {
            "is_enabled": True,
            "daily_trade_cap": 5
        }

    def execute(self, stance):
        return agents.execute_paper_decision(
            user_id="test-user",
            team_id="test-team",
            ownership=self.ownership,
            market_slug="test-market",
            final_stance=stance,
            quantity=5,
            limit_price=0.50
        )

    def test_no_trade(self):
        with patch.object(
            agents.polymarket, "place_order"
        ) as order:
            result = self.execute("NO_TRADE")
            self.assertEqual(result["status"], "skipped")
            order.assert_not_called()

    def test_invalid_stance(self):
        with patch.object(
            agents.polymarket, "place_order"
        ) as order:
            with self.assertRaises(HTTPException) as error:
                self.execute(None)

            self.assertEqual(error.exception.status_code, 400)
            order.assert_not_called()

    def test_disabled_team(self):
        self.ownership["is_enabled"] = False

        with patch.object(
            agents.polymarket, "place_order"
        ) as order:
            with self.assertRaises(HTTPException) as error:
                self.execute("YES")

            self.assertEqual(error.exception.status_code, 403)
            order.assert_not_called()

    def test_live_mode_blocked(self):
        with (
            patch.object(
                agents.polymarket, "get_mode",
                return_value="live"
            ),
            patch.object(
                agents.polymarket, "place_order"
            ) as order
        ):
            with self.assertRaises(HTTPException) as error:
                self.execute("YES")

            self.assertEqual(error.exception.status_code, 403)
            order.assert_not_called()

    def test_paper_execution(self):
        with (
            patch.object(
                agents.polymarket, "get_mode",
                return_value="paper"
            ),
            patch.object(
                agents.polymarket, "enforce_paper_daily_cap"
            ) as cap,
            patch.object(
                agents.polymarket, "place_order",
                return_value={"id": "mock-order"}
            ) as order
        ):
            for stance in ("YES", "NO"):
                with self.subTest(stance=stance):
                    result = self.execute(stance)

                    self.assertEqual(result["mode"], "paper")
                    self.assertEqual(result["status"], "submitted")
                    self.assertTrue(
                        order.call_args.kwargs["paper_only"]
                    )
                    self.assertEqual(
                        order.call_args.kwargs["outcome"],
                        stance.lower()
                    )

                    cap.assert_called_with(
                        "test-user", "test-team", 5
                    )


if __name__ == "__main__":
    unittest.main()
