
import unittest
from unittest.mock import patch
from fastapi import HTTPException

import agents


class TestLiveOrderGuard(unittest.TestCase):

    def setUp(self):
        for name, target in [
            ("lock", "agents.live_execution_lock"),
            ("authorize", "agents.polymarket.require_live_agent_authorization"),
            ("db", "agents.get_admin_client"),
            ("cap", "agents.polymarket.enforce_live_daily_cap")
        ]:
            patcher = patch(target)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

        self.query = self.db.return_value.table.return_value
        self.query.select.return_value = self.query
        self.query.eq.return_value = self.query

        self.query.execute.return_value.data = [{
            "id": "owned-team-1",
            "is_enabled": True,
            "daily_trade_cap": 1
        }]

    def guard(self):
        return agents.live_order_guard(
            user_id="user-1",
            team_id="team-1",
            user_team_id="owned-team-1",
            team_name="Crypto 15-Minute Team",
            confirmed=True
        )

    def test_valid_execution(self):
        with self.guard():
            self.cap.assert_called_once_with(
                "user-1", "team-1", 1
            )

        self.lock.assert_called_once_with("user-1")
        self.authorize.assert_called_once_with("user-1", True)

    def test_missing_ownership(self):
        self.query.execute.return_value.data = []

        with self.assertRaises(HTTPException):
            with self.guard():
                self.fail("Execution should be blocked")

        self.cap.assert_not_called()

    def test_disabled_team(self):
        self.query.execute.return_value.data[0]["is_enabled"] = False

        with self.assertRaises(HTTPException):
            with self.guard():
                self.fail("Execution should be blocked")

        self.cap.assert_not_called()

    def test_authorization_failure(self):
        self.authorize.side_effect = HTTPException(
            status_code=403,
            detail="Unauthorized"
        )

        with self.assertRaises(HTTPException):
            with self.guard():
                self.fail("Execution should be blocked")

        self.db.assert_not_called()

    def test_daily_cap_failure(self):
        self.cap.side_effect = HTTPException(
            status_code=403,
            detail="Daily cap reached"
        )

        with self.assertRaises(HTTPException):
            with self.guard():
                self.fail("Execution should be blocked")


if __name__ == "__main__":
    unittest.main()
