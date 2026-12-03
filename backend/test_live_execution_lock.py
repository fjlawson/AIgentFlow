
import unittest
from unittest.mock import patch
from fastapi import HTTPException

from live_execution_lock import live_execution_lock


class TestLiveExecutionLock(unittest.TestCase):

    @patch.dict("os.environ", {"DATABASE_URL": ""})
    def test_missing_database_url(self):
        with self.assertRaises(HTTPException) as error:
            with live_execution_lock("user-1"):
                pass

        self.assertEqual(error.exception.status_code, 503)

    @patch.dict("os.environ", {"DATABASE_URL": "mock-url"})
    @patch("live_execution_lock.psycopg.connect")
    def test_lock_acquired(self, connect):
        conn = connect.return_value
        conn.execute.return_value.fetchone.return_value = (True,)

        with live_execution_lock("user-1"):
            pass

        self.assertEqual(conn.execute.call_count, 2)
        conn.close.assert_called_once()

    @patch.dict("os.environ", {"DATABASE_URL": "mock-url"})
    @patch("live_execution_lock.psycopg.connect")
    def test_concurrent_execution_blocked(self, connect):
        conn = connect.return_value
        conn.execute.return_value.fetchone.return_value = (False,)

        with self.assertRaises(HTTPException) as error:
            with live_execution_lock("user-1"):
                self.fail("Execution should have been blocked")

        self.assertEqual(error.exception.status_code, 409)
        conn.close.assert_called_once()

    @patch.dict("os.environ", {"DATABASE_URL": "mock-url"})
    @patch("live_execution_lock.psycopg.connect")
    def test_lock_released_after_failure(self, connect):
        conn = connect.return_value
        conn.execute.return_value.fetchone.return_value = (True,)

        with self.assertRaises(RuntimeError):
            with live_execution_lock("user-1"):
                raise RuntimeError("Execution failed")

        self.assertEqual(conn.execute.call_count, 2)
        conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
