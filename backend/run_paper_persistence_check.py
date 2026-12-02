from dotenv import load_dotenv

load_dotenv()

from unittest.mock import patch
from uuid import uuid4

import polymarket
from agents import execute_paper_decision
from openrouter import get_admin_client


TEAM_ID = "6ca2dd8e-c67a-4aac-bf5c-93c958b89ef5"
USER_TEAM_ID = "3053d40b-38ea-47f3-9e97-11d686e1a4b2"

assert polymarket.get_mode() == "paper", "Paper mode required"

db = get_admin_client()

ownership = (
    db.table("user_teams")
    .select("*")
    .eq("id", USER_TEAM_ID)
    .eq("owned", True)
    .single()
    .execute()
).data

user_id = ownership["user_id"]
slug = f"synthetic-paper-test-{uuid4()}"

market = {
    "slug": slug,
    "status": "MARKET_STATUS_OPEN",
    "orderPriceMinTickSize": 0.01,
    "minimumTradeQty": 0.01
}

book = {
    "slug": slug,
    "bids": [{"price": 0.59, "qty": 100}],
    "offers": [{"price": 0.60, "qty": 100}]
}

snapshot = {
    "market": {"minimum_quantity": 0.01},
    "order_book": book
}

parameters = polymarket.get_paper_order_parameters(
    snapshot, "YES"
)

print("Synthetic test market:", slug)

try:
    with patch.object(polymarket, "get_market", return_value=market), \
         patch.object(polymarket, "fetch_book", return_value=book):

        result = execute_paper_decision(
            user_id=user_id,
            team_id=TEAM_ID,
            ownership=ownership,
            market_slug=slug,
            final_stance="YES",
            quantity=parameters["quantity"],
            limit_price=parameters["limit_price"]
        )

    print("Execution result:", result)

    rows = (
        db.table("polymarket_orders")
        .select("*")
        .eq("user_id", user_id)
        .eq("market_slug", slug)
        .eq("mode", "paper")
        .execute()
    ).data

    assert len(rows) == 1, "Order persistence failed"
    assert rows[0]["status"] == "filled"
    assert rows[0]["filled_quantity"] == 1

    print("PASS: Paper order submitted")
    print("PASS: Order filled")
    print("PASS: Order persisted in Supabase")

finally:
    db.table("polymarket_orders").delete() \
        .eq("user_id", user_id) \
        .eq("market_slug", slug) \
        .eq("mode", "paper") \
        .execute()

    print("Synthetic test order cleaned up")