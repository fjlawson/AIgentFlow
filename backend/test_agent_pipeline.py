
import json
import unittest
from unittest.mock import patch, MagicMock
import agents


class TestAgentPipeline(unittest.TestCase):

    def run_pipeline(self, stance, paper=False, live=False):
        market = {
            "slug": "test-market",
            "yes_price": 0.50,
            "no_price": 0.50
        }

        book = {
            "bids": [{"price": 0.49, "qty": 100}],
            "offers": [{"price": 0.50, "qty": 100}]
        }

        agent_rows = [
            {
                "id": str(i),
                "name": name,
                "role": name,
                "system_prompt": name,
                "default_model": "openai/gpt-4o"
            }
            for i, name in enumerate(agents.AGENT_ORDER)
        ]

        tables = {
            "teams": [
                {"id": "test-team", "name": "Test Team"}
            ],
            "user_teams": [
                {
                    "id": "test-ownership",
                    "team_name": "Test Team",
                    "is_enabled": True,
                    "daily_trade_cap": 5
                }
            ],
            "team_agents": agent_rows,
            "user_agent_settings": []
        }

        activity_rows = []

        def mock_table(name):
            query = MagicMock()
            query.select.return_value = query
            query.eq.return_value = query

            if name == "agent_activity":
                def capture_activity(row):
                    activity_rows.append(row)
                    return query

                query.insert.side_effect = capture_activity
            else:
                query.execute.return_value.data = tables[name]

            return query

        def mock_tool(run, name, args):
            if name == "get_market":
                return json.dumps(market)
            if name == "get_order_book":
                return json.dumps(book)
            raise AssertionError("Unexpected tool call")

        with (
            patch.object(agents, "get_admin_client") as db,
            patch.object(
                agents.polymarket_tools,
                "run_tool",
                side_effect=mock_tool
            ),
            patch.object(
                agents,
                "ask_model",
                side_effect=[
                    "Research completed.",
                    "Risk analysis completed.",
                    "Validation completed.",
                    f"Decision completed.\nFINAL_STANCE: {stance}"
                ]
            ) as model,
            patch.object(
                agents.polymarket, "get_mode",
                return_value="live" if live else "paper"
            ),
            patch.object(
                agents.polymarket,
                "require_live_agent_authorization"
            ) as authorize,
            patch.object(
                agents,
                "execute_live_decision",
                return_value={
                    "status": "skipped" if stance == "NO_TRADE"
                    else "submitted",
                    "mode": "live",
                    "reason": "NO_TRADE" if stance == "NO_TRADE"
                    else None
                }
            ) as live_execute,
            patch.object(
                agents.polymarket, "enforce_paper_daily_cap"
            ) as cap,
            patch.object(
                agents.polymarket, "place_order",
                return_value={"id": "mock-paper-order"}
            ) as order
        ):
            db.return_value.table.side_effect = mock_table

            result = agents.run_team(
                agents.RunTeamRequest(
                    team_id="test-team",
                    market_slug="test-market",
                    paper_execution=paper,
                    live_execution=live,
                    paper_quantity=5,
                    paper_limit_price=0.50
                ),
                user_id="test-user"
            )

            self.assertEqual(result["final_stance"], stance)
            self.assertEqual(len(result["agents"]), 4)
            self.assertEqual(model.call_count, 4)
            self.assertEqual(
                result["market_snapshot"]["market"], market
            )

            self.assertEqual(
                [a["name"] for a in result["agents"]],
                agents.AGENT_ORDER
            )

            final_prompt = model.call_args.kwargs["prompt"]

            self.assertIn("Research completed.", final_prompt)
            self.assertIn("Risk analysis completed.", final_prompt)
            self.assertIn("Validation completed.", final_prompt)

            self.assertEqual(
                len(activity_rows),
                7 if paper or live else 6
            )

            self.assertEqual(
                activity_rows[0]["event_type"],
                "system"
            )

            self.assertEqual(
                activity_rows[-1]["event_type"],
                "completed"
            )

            self.assertIn(
                f"Final stance: {stance}",
                activity_rows[-1]["message"]
            )

            for index, agent in enumerate(agent_rows):
                self.assertEqual(
                    activity_rows[index + 1]["team_agent_id"],
                    agent["id"]
                )

            self.assertTrue(
                all(
                    row["user_team_id"] == "test-ownership"
                    for row in activity_rows
                )
            )

            if live:
                self.assertEqual(result["mode"], "live")
                self.assertEqual(
                    result["execution"]["status"],
                    "skipped" if stance == "NO_TRADE"
                    else "submitted"
                )

                authorize.assert_called_once_with(
                    "test-user", True
                )

                live_execute.assert_called_once()
                self.assertEqual(
                    live_execute.call_args.kwargs["final_stance"],
                    stance
                )

                order.assert_not_called()
                cap.assert_not_called()

            elif not paper:
                self.assertEqual(result["mode"], "read_only")
                self.assertIsNone(result["execution"])
                order.assert_not_called()
                cap.assert_not_called()

            elif stance == "NO_TRADE":
                self.assertEqual(result["mode"], "paper")
                self.assertEqual(
                    result["execution"]["status"], "skipped"
                )
                order.assert_not_called()
                cap.assert_not_called()

            else:
                self.assertEqual(result["mode"], "paper")
                self.assertEqual(
                    result["execution"]["status"], "submitted"
                )

                cap.assert_called_once_with(
                    "test-user", "test-team", 5
                )

                order.assert_called_once_with(
                    user_id="test-user",
                    slug="test-market",
                    outcome=stance.lower(),
                    quantity=5,
                    limit_price=0.50,
                    team_id="test-team",
                    paper_only=True
                )

    def test_read_only_pipeline(self):
        self.run_pipeline("YES")

    def test_paper_no_trade(self):
        self.run_pipeline("NO_TRADE", paper=True)

    def test_paper_yes(self):
        self.run_pipeline("YES", paper=True)

    def test_paper_no(self):
        self.run_pipeline("NO", paper=True)

    def test_live_yes(self):
        self.run_pipeline("YES", live=True)

    def test_live_no(self):
        self.run_pipeline("NO", live=True)

    def test_live_no_trade(self):
        self.run_pipeline("NO_TRADE", live=True)


if __name__ == "__main__":
    unittest.main()
