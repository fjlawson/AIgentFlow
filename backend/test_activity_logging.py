import unittest
from unittest.mock import MagicMock
import agents


class TestActivityLogging(unittest.TestCase):

    def test_agent_activity(self):
        db = MagicMock()

        result = agents.log_activity(
            db,
            user_team_id="test-team",
            event_type="completed",
            message="Market Research Agent completed",
            team_agent_id="test-agent"
        )

        self.assertTrue(result)

        db.table.assert_called_once_with("agent_activity")

        db.table.return_value.insert.assert_called_once_with({
            "user_team_id": "test-team",
            "team_agent_id": "test-agent",
            "event_type": "completed",
            "message": "Market Research Agent completed"
        })

    def test_team_activity(self):
        db = MagicMock()

        result = agents.log_activity(
            db,
            user_team_id="test-team",
            event_type="system",
            message="Team execution started"
        )

        self.assertTrue(result)

        row = db.table.return_value.insert.call_args.args[0]

        self.assertIsNone(row["team_agent_id"])

    def test_logging_failure(self):
        db = MagicMock()

        db.table.side_effect = Exception("Database unavailable")

        with self.assertLogs(agents.logger, level="WARNING"):
            result = agents.log_activity(
                db,
                user_team_id="test-team",
                event_type="error",
                message="Test failure"
            )

        self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()