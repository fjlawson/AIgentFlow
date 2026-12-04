import unittest
from unittest.mock import patch, MagicMock

from fastapi import HTTPException
import polymarket

RAW_BOOK = {"marketData": {
    "bids": [
        {"px": {"value": "0.40"}, "qty": "10"},
        {"px": {"value": "0.45"}, "qty": "20"}
    ],
    "offers": [{"px": {"value": "0.50"}, "qty": "5"}]
}}


class TestFetchBook(unittest.TestCase):

    def test_uses_signed_request_with_creds(self):
        creds = {"key_id": "k", "secret_key": "s"}

        with (
            patch.object(polymarket, "signed_request", return_value=RAW_BOOK) as signed,
            patch.object(polymarket, "public_get") as public
        ):
            book = polymarket.fetch_book("slug", creds)

        signed.assert_called_once_with(creds, "GET", "/v1/markets/slug/book")
        public.assert_not_called()
        self.assertEqual(book["bids"][0], {"price": 0.45, "qty": 20.0})
        self.assertEqual(book["offers"], [{"price": 0.5, "qty": 5.0}])

    def test_uses_public_gateway_without_creds(self):
        with (
            patch.object(polymarket, "signed_request") as signed,
            patch.object(polymarket, "public_get", return_value=RAW_BOOK) as public
        ):
            book = polymarket.fetch_book("slug")

        public.assert_called_once_with("/v1/markets/slug/book")
        signed.assert_not_called()
        self.assertEqual(book["bids"][0], {"price": 0.45, "qty": 20.0})


class TestSignedRequestRetry(unittest.TestCase):
    creds = {"key_id": "k", "secret_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}

    def test_get_retries_after_rate_limit(self):
        limited = MagicMock(status_code=429)
        ok = MagicMock(status_code=200, content=b"{}")
        ok.json.return_value = {"ok": True}

        with (
            patch.object(polymarket.httpx, "request", side_effect=[limited, ok]) as request,
            patch.object(polymarket.time, "sleep") as sleep
        ):
            result = polymarket.signed_request(self.creds, "GET", "/v1/x")

        self.assertEqual(result, {"ok": True})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_post_is_not_retried(self):
        limited = MagicMock(status_code=429)

        with (
            patch.object(polymarket.httpx, "request", return_value=limited) as request,
            patch.object(polymarket.time, "sleep") as sleep
        ):
            with self.assertRaises(HTTPException) as error:
                polymarket.signed_request(self.creds, "POST", "/v1/orders", body={})

        self.assertEqual(error.exception.status_code, 429)
        request.assert_called_once()
        sleep.assert_not_called()


class TestMarketDataCreds(unittest.TestCase):

    def test_saved_key_wins(self):
        saved = {"key_id": "mine", "secret_key": "s"}

        with (
            patch.object(polymarket, "find_credentials", return_value=saved),
            patch.dict(polymarket.os.environ, {"POLYMARKET_KEY_ID": "server", "POLYMARKET_SECRET_KEY": "x"})
        ):
            self.assertEqual(polymarket.market_data_creds("u"), saved)

    def test_falls_back_to_server_key(self):
        with (
            patch.object(polymarket, "find_credentials", side_effect=HTTPException(status_code=400)),
            patch.dict(polymarket.os.environ, {"POLYMARKET_KEY_ID": "server", "POLYMARKET_SECRET_KEY": "x"})
        ):
            self.assertEqual(
                polymarket.market_data_creds("u"),
                {"key_id": "server", "secret_key": "x"}
            )

    def test_none_when_no_key_at_all(self):
        with (
            patch.object(polymarket, "find_credentials", side_effect=HTTPException(status_code=400)),
            patch.dict(polymarket.os.environ, {}, clear=True)
        ):
            self.assertIsNone(polymarket.market_data_creds("u"))


if __name__ == "__main__":
    unittest.main()
