import json
import time
from collections import Counter
from datetime import datetime
from getpass import getpass
from pathlib import Path
from unittest.mock import patch

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

from fastapi.security import HTTPAuthorizationCredentials
from agents import RunTeamRequest, run_team
from openrouter import get_user_id
import polymarket_tools

TEAM_ID = "c075ed15-175d-4d8f-a1a5-6ef09ccdb081"
MARKET_SLUG = "aimrc-company1-2026-12-31-google"
TOTAL_RUNS = 12


def main():
    token = getpass("Enter your access token: ").strip()

    user_id = get_user_id(
        HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials=token
        )
    )

    # Retrieve market data once
    snapshot = {
        "market": polymarket_tools.market_details(MARKET_SLUG),
        "order_book": polymarket_tools.polymarket.get_book(MARKET_SLUG)
    }

    # Return identical market data for every run
    def frozen_tool(run, name, args):
        if args.get("slug") != MARKET_SLUG:
            raise RuntimeError("Unexpected market slug")

        if name == "get_market":
            return json.dumps(snapshot["market"])

        if name == "get_order_book":
            return json.dumps(snapshot["order_book"])

        raise RuntimeError("Tool not permitted during testing")

    results = []

    filename = (
        "consistency_results_"
        + datetime.now().strftime("%Y%m%d_%H%M%S")
        + ".json"
    )

    with patch.object(
        polymarket_tools,
        "run_tool",
        side_effect=frozen_tool
    ):
        for number in range(1, TOTAL_RUNS + 1):
            print(f"\nRunning test {number}/{TOTAL_RUNS}...")

            start = time.perf_counter()

            result = run_team(
                RunTeamRequest(
                    team_id=TEAM_ID,
                    market_slug=MARKET_SLUG
                ),
                user_id=user_id
            )

            elapsed = round(time.perf_counter() - start, 2)

            assert result["mode"] == "read_only"
            assert result["market_snapshot"] == snapshot

            stance = result["final_stance"]

            results.append({
                "run": number,
                "stance": stance,
                "duration_seconds": elapsed,
                "result": result
            })

            # Save after every completed run
            Path(filename).write_text(
                json.dumps(results, indent=2),
                encoding="utf-8"
            )

            print(f"Stance: {stance}")
            print(f"Duration: {elapsed} seconds")

    counts = Counter(
        item["stance"] or "INVALID"
        for item in results
    )

    print("\n--- FINAL RESULTS ---")

    for stance in ["YES", "NO", "NO_TRADE", "INVALID"]:
        count = counts[stance]
        print(f"{stance}: {count}/{TOTAL_RUNS}")

    print(f"\nResults saved to {filename}")


if __name__ == "__main__":
    main()