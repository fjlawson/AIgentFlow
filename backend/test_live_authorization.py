
import unittest
from unittest.mock import patch
from fastapi import HTTPException

import polymarket


class TestLiveAuthorization(unittest.TestCase):

    @patch("polymarket.find_credentials")
    def test_confirmation_required(self, credentials):
        with self.assertRaises(HTTPException) as error:
            polymarket.require_live_agent_authorization("user-1", False)

        self.assertEqual(error.exception.status_code, 403)
        credentials.assert_not_called()

    @patch("polymarket.get_mode", return_value="paper")
    def test_paper_mode_blocked(self, mode):
        with self.assertRaises(HTTPException) as error:
            polymarket.require_live_agent_authorization("user-1", True)

        self.assertEqual(error.exception.status_code, 403)

    @patch("polymarket.get_mode", return_value="live")
    @patch.dict("os.environ", {"ALLOW_LIVE_AGENT_EXECUTION": "false"})
    def test_live_execution_disabled(self, mode):
        with self.assertRaises(HTTPException) as error:
            polymarket.require_live_agent_authorization("user-1", True)

        self.assertEqual(error.exception.status_code, 403)

    @patch("polymarket.get_mode", return_value="live")
    @patch.dict("os.environ", {"ALLOW_LIVE_AGENT_EXECUTION": "true"})
    @patch("polymarket.find_credentials")
    def test_missing_credentials(self, credentials, mode):
        credentials.side_effect = HTTPException(
            status_code=400,
            detail="Missing credentials"
        )

        with self.assertRaises(HTTPException) as error:
            polymarket.require_live_agent_authorization("user-1", True)

        self.assertEqual(error.exception.status_code, 400)

    @patch("polymarket.get_mode", return_value="live")
    @patch.dict("os.environ", {"ALLOW_LIVE_AGENT_EXECUTION": "true"})
    @patch("polymarket.find_credentials")
    def test_authorized_execution(self, credentials, mode):
        credentials.return_value = {"key_id": "mock-key"}

        result = polymarket.require_live_agent_authorization(
            "user-1", True
        )

        self.assertEqual(result, credentials.return_value)
        credentials.assert_called_once_with("user-1")


if __name__ == "__main__":
    unittest.main()
