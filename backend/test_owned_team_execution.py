
import unittest
from unittest.mock import patch, MagicMock
from uuid import UUID

import agents


class TestOwnedTeamExecution(unittest.TestCase):

    def setUp(self):
        for name, target in [
            ("db", "agents.get_admin_client"),
            ("mode", "agents.polymarket.get_mode"),
            ("run", "agents.run_team"),
            ("snapshot", "agents.polymarket.snapshot_portfolio")
        ]:
            patcher = patch(target)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

        self.team_id = UUID(
            "00000000-0000-0000-0000-000000000001"
        )

        def mock_table(name):
            query = MagicMock()
            query.select.return_value = query
            query.eq.return_value = query

            if name == "user_teams":
                query.execute.return_value.data = [{
                    "id": str(self.team_id),
                    "team_name": "Crypto 15-Minute Team",
                    "is_enabled": True,
                    "owned": True
                }]
            elif name == "teams":
                query.execute.return_value.data = [
                    {"id": "catalog-team"}
                ]

            return query

        self.db.return_value.table.side_effect = mock_table
        self.run.return_value = {"execution": None}

    def test_default_paper_execution(self):
        self.mode.return_value = "paper"

        agents.run_owned_team(
            self.team_id,
            user_id="test-user"
        )

        request = self.run.call_args.kwargs["details"]
        self.assertTrue(request.paper_execution)
        self.assertFalse(request.live_execution)

    def test_live_without_confirmation(self):
        self.mode.return_value = "live"

        agents.run_owned_team(
            self.team_id,
            user_id="test-user"
        )

        request = self.run.call_args.kwargs["details"]
        self.assertFalse(request.live_execution)
        self.assertFalse(request.paper_execution)

    def test_confirmed_live_execution(self):
        self.mode.return_value = "live"

        agents.run_owned_team(
            self.team_id,
            user_id="test-user",
            request_body=agents.RunOwnedTeamRequest(
                live_execution=True
            )
        )

        request = self.run.call_args.kwargs["details"]
        self.assertTrue(request.live_execution)
        self.assertFalse(request.paper_execution)

    def test_portfolio_snapshot_after_submission(self):
        self.mode.return_value = "live"
        self.run.return_value = {
            "execution": {"status": "submitted"}
        }

        result = agents.run_owned_team(
            self.team_id,
            user_id="test-user",
            request_body=agents.RunOwnedTeamRequest(
                live_execution=True
            )
        )

        self.snapshot.assert_called_once_with("test-user")
        self.assertTrue(result["portfolio_snapshot_saved"])


if __name__ == "__main__":
    unittest.main()
