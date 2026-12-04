import json
import time
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock
from fastapi import HTTPException

import agents
import openrouter
import polymarket


class TestWindowTiming(unittest.TestCase):

    def test_five_minute_window(self):
        now = datetime(2026, 1, 1, 12, 7, 20, tzinfo=timezone.utc)

        timing = polymarket.window_timing("5m", now)

        self.assertEqual(timing["window_start"], "2026-01-01T12:05:00+00:00")
        self.assertEqual(timing["next_window_start"], "2026-01-01T12:10:00+00:00")
        self.assertEqual(timing["seconds_since_start"], 140)
        self.assertEqual(timing["seconds_until_next"], 160)

    def test_fifteen_minute_window(self):
        now = datetime(2026, 1, 1, 12, 15, 4, tzinfo=timezone.utc)

        timing = polymarket.window_timing("15m", now)

        self.assertEqual(timing["window_start"], "2026-01-01T12:15:00+00:00")
        self.assertEqual(timing["seconds_since_start"], 4)
        self.assertEqual(timing["seconds_until_next"], 896)


class TestCryptoBoard(unittest.TestCase):

    def make_market(self, symbol, price_to_beat={"value": "100", "currency": "USD"}):
        end = datetime.now(timezone.utc) + timedelta(seconds=200)
        return {
            "slug": f"{symbol}-updown-5m-1",
            "asset_symbol": symbol,
            "price_to_beat": price_to_beat,
            "window_end": end.isoformat()
        }

    def history(self, symbol, seconds):
        now = int(time.time())
        return {"series": [{"candles": [
            {"timestamp": now - 5, "close": "101"},
            {"timestamp": now - 10, "close": "100"}
        ]}]}

    def run_board(self, markets):
        book = {
            "bids": [{"price": 0.49, "qty": 100}],
            "offers": [{"price": 0.50, "qty": 100}]
        }
        with (
            patch.object(
                polymarket, "current_crypto_market",
                side_effect=lambda symbol, duration: next(
                    (m for m in markets if m["asset_symbol"] == symbol), None
                )
            ),
            patch.object(polymarket, "get_book", return_value=book),
            patch.object(
                polymarket, "get_asset_price_history",
                side_effect=self.history
            )
        ):
            return polymarket.crypto_board("5m")

    def test_orders_coins_and_builds_summary(self):
        board = self.run_board([
            self.make_market("eth"), self.make_market("btc")
        ])

        self.assertEqual([c["coin"] for c in board["coins"]], ["BTC", "ETH"])
        self.assertEqual(board["slugs"]["BTC"], "btc-updown-5m-1")

        btc = board["coins"][0]
        self.assertEqual(btc["latest_price"], 101)
        self.assertEqual(btc["gap_usd"], 1.0)
        self.assertEqual(btc["gap_pct"], 1.0)
        self.assertEqual(btc["move_pct"], 1.0)
        self.assertEqual(btc["up_price"], 0.5)
        self.assertEqual(btc["down_price"], 0.51)
        self.assertEqual(btc["recent_closes"], [100, 101])

    def test_skips_coin_without_price_to_beat(self):
        board = self.run_board([self.make_market("btc", price_to_beat=None)])

        self.assertEqual(board["coins"], [])

    def test_skips_coin_whose_book_is_not_ready(self):
        good_book = {
            "bids": [{"price": 0.49, "qty": 100}],
            "offers": [{"price": 0.50, "qty": 100}]
        }

        def book(slug, creds=None):
            if slug.startswith("btc"):
                raise HTTPException(status_code=502, detail="not ready")
            return good_book

        with (
            patch.object(
                polymarket, "current_crypto_market",
                side_effect=lambda symbol, duration: next(
                    (m for m in [self.make_market("btc"), self.make_market("eth")]
                     if m["asset_symbol"] == symbol), None
                )
            ),
            patch.object(polymarket, "get_book", side_effect=book),
            patch.object(
                polymarket, "get_asset_price_history",
                side_effect=self.history
            )
        ):
            board = polymarket.crypto_board("5m")

        self.assertEqual([c["coin"] for c in board["coins"]], ["ETH"])


class TestAskModelMaxTokens(unittest.TestCase):

    def ask(self, **kwargs):
        with (
            patch.object(openrouter, "find_saved_key", return_value="x"),
            patch.object(openrouter, "get_fernet") as fernet,
            patch.object(
                openrouter, "send_chat", return_value={"content": "hi"}
            ) as send
        ):
            fernet.return_value.decrypt.return_value = b"key"
            openrouter.ask_model("user", "model", "prompt", **kwargs)
            return send.call_args[0][1]

    def test_sent_when_given(self):
        self.assertEqual(self.ask(max_tokens=400)["max_tokens"], 400)

    def test_left_out_by_default(self):
        body = self.ask()
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("reasoning", body)

    def test_reasoning_effort_sent_when_given(self):
        self.assertEqual(self.ask(reasoning_effort="low")["reasoning"], {"effort": "low"})


class TestCryptoRun(unittest.TestCase):

    def run_crypto(
        self, timing, board, decision="FINAL_TRADE: ETH DOWN",
        fresh_book=None, validation="TEST_SKIP"
    ):
        agent_rows = [
            {
                "id": str(i), "name": name, "role": name,
                "system_prompt": name, "default_model": "m"
            }
            for i, name in enumerate(agents.AGENT_ORDER)
        ]
        tables = {
            "teams": [{"id": "t", "name": "Crypto 5-Minute Team"}],
            "user_teams": [{
                "id": "ut", "team_name": "Crypto 5-Minute Team",
                "is_enabled": True, "daily_trade_cap": 5
            }],
            "team_agents": agent_rows,
            "user_agent_settings": []
        }

        def mock_table(name):
            query = MagicMock()
            query.select.return_value = query
            query.eq.return_value = query
            query.execute.return_value.data = tables.get(name)
            return query

        market = {
            "slug": "eth-slug",
            "window_end": (
                datetime.now(timezone.utc) + timedelta(seconds=200)
            ).isoformat()
        }
        book = {
            "bids": [{"price": 0.49, "qty": 100}],
            "offers": [{"price": 0.50, "qty": 100}]
        }

        # the first call is the snapshot after the decision, later ones are the refresh
        books = [book, fresh_book or book]

        def mock_tool(run, name, args):
            return json.dumps(market if name == "get_market" else book)

        with (
            patch.object(agents, "get_admin_client") as db,
            patch.object(
                agents.polymarket, "window_timing", return_value=timing
            ),
            patch.object(
                agents.polymarket, "crypto_board", return_value=board
            ),
            patch.object(agents.polymarket_tools, "start_run"),
            patch.object(
                agents.polymarket_tools, "market_details", return_value=market
            ),
            patch.object(
                agents.polymarket, "get_book",
                side_effect=lambda *args, **kwargs: books.pop(0) if len(books) > 1 else books[0]
            ),
            patch.object(
                agents.polymarket, "market_data_creds", return_value=None
            ),
            patch.object(
                agents.polymarket_tools, "run_tool", side_effect=mock_tool
            ),
            patch.object(
                agents, "ask_model",
                side_effect=["a", "b", "c", f"done\n{decision}"]
            ) as model,
            patch.object(agents.polymarket, "get_mode", return_value="paper"),
            patch.object(agents, "execute_paper_decision") as paper,
            patch.object(agents.polymarket, "enforce_paper_daily_cap"),
            patch.object(
                agents.polymarket, "get_market",
                return_value={
                    "status": "MARKET_STATUS_OPEN",
                    "category": "crypto",
                    "assetPriceTerms": {
                        "horizon": "5m",
                        "windowEnd": market["window_end"]
                    }
                }
            ),
            patch.object(
                agents, "validate_crypto_paper_order",
                return_value=validation
            )
        ):
            db.return_value.table.side_effect = mock_table
            result = agents.run_team(
                agents.RunTeamRequest(team_id="t", paper_execution=True),
                user_id="u"
            )
            return result, model, paper

    def timing(self, since):
        return {
            "window_start": "s", "next_window_start": "n",
            "seconds_since_start": since, "seconds_until_next": 300 - since
        }

    def board(self):
        return {
            "coins": [
                {"coin": "BTC", "up_price": 0.4, "down_price": 0.6},
                {"coin": "ETH", "up_price": 0.5, "down_price": 0.5}
            ],
            "slugs": {"BTC": "btc-slug", "ETH": "eth-slug"}
        }

    def test_waits_when_window_already_started(self):
        result, model, _ = self.run_crypto(self.timing(130), self.board())

        self.assertEqual(result["status"], "waiting")
        self.assertEqual(result["seconds_until_next"], 170)
        self.assertEqual(model.call_count, 0)

    def test_waits_briefly_when_board_is_empty(self):
        board = {"coins": [], "slugs": {}}

        result, model, _ = self.run_crypto(self.timing(10), board)

        self.assertEqual(result["status"], "waiting")
        self.assertEqual(result["seconds_until_next"], 10)
        self.assertEqual(result["wait_reason"], "markets_not_ready")

    def test_trades_the_chosen_coin(self):
        result, model, _ = self.run_crypto(self.timing(10), self.board())

        self.assertEqual(result["trade"], {"coin": "ETH", "direction": "DOWN"})
        self.assertEqual(result["final_stance"], "NO")
        self.assertEqual(result["market_slug"], "eth-slug")
        self.assertEqual(result["execution"]["reason"], "TEST_SKIP")
        self.assertEqual(model.call_args.kwargs["max_tokens"], 2000)
        self.assertEqual(model.call_args.kwargs["reasoning_effort"], "low")

    def test_skips_when_price_moved_too_far(self):
        # buying NO costs 1 - best bid, so a 0.34 bid means 0.66 against the board's 0.50
        fresh = {"bids": [{"price": 0.34, "qty": 100}], "offers": [{"price": 0.36, "qty": 100}]}

        result, _, paper = self.run_crypto(
            self.timing(10), self.board(), fresh_book=fresh, validation=None
        )

        self.assertEqual(result["execution"]["reason"], "PRICE_MOVED")
        paper.assert_not_called()

    def test_sizes_the_order_from_the_refreshed_book(self):
        fresh = {"bids": [{"price": 0.40, "qty": 100}], "offers": [{"price": 0.42, "qty": 100}]}

        _, _, paper = self.run_crypto(
            self.timing(10), self.board(), fresh_book=fresh, validation=None
        )

        # NO costs 0.60 now, the board book would have given 0.53
        self.assertEqual(paper.call_args.kwargs["limit_price"], 0.62)

    def test_unclear_decision_follows_favorite(self):
        result, _, _ = self.run_crypto(
            self.timing(10), self.board(), decision="no idea"
        )

        self.assertEqual(result["trade"], {"coin": "BTC", "direction": "DOWN"})


if __name__ == "__main__":
    unittest.main()


class TestPublicGetRetry(unittest.TestCase):

    def test_retries_after_rate_limit(self):
        limited = MagicMock(status_code=429)
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"markets": []}

        with (
            patch.object(polymarket.httpx, "get", side_effect=[limited, ok]) as get,
            patch.object(polymarket.time, "sleep") as sleep
        ):
            self.assertEqual(polymarket.public_get("/v1/markets"), {"markets": []})

        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_gives_up_after_three_tries(self):
        limited = MagicMock(status_code=429)

        with (
            patch.object(polymarket.httpx, "get", return_value=limited) as get,
            patch.object(polymarket.time, "sleep")
        ):
            with self.assertRaises(HTTPException):
                polymarket.public_get("/v1/markets")

        self.assertEqual(get.call_count, 3)
