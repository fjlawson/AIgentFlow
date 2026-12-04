import json
import re
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool
from datetime import datetime, timezone
from uuid import UUID
from contextlib import contextmanager
from live_execution_lock import live_execution_lock

from openrouter import ask_model, get_user_id, get_admin_client
import polymarket_tools
import polymarket
import logging

router = APIRouter(prefix="/agents", tags=["Agents"])
logger = logging.getLogger(__name__)

AGENT_ORDER = [
    "Market Research Agent",
    "Risk Analysis Agent",
    "Validation Agent",
    "Decision & Execution Agent"
]

# how far into a window a crypto run may still start. Polymarket brings a new
# window's order books online anywhere from 20 to 100 seconds after it opens
START_GRACE_SECONDS = {"5m": 120, "15m": 300, "1h": 600}
# waiting for the next hour could take up to 60 minutes, so hourly teams may
# join the current window until 15 minutes are left
JOIN_UNTIL_SECONDS = {"1h": 2700}
# safety net in case the market jumped while the agents were deciding
PRICE_MOVED_LIMIT = 0.15
RETRY_SECONDS = 10


class RunTeamRequest(BaseModel):
    team_id: str
    market_slug: str | None = None
    paper_execution: bool = False
    paper_quantity: int | None = None
    paper_limit_price: float | None = None
    live_execution: StrictBool = False

class RunOwnedTeamRequest(BaseModel):
    live_execution: StrictBool = False

def log_activity(
    db,
    user_team_id,
    event_type,
    message,
    team_agent_id=None
):
    try:
        db.table("agent_activity").insert({
            "user_team_id": user_team_id,
            "team_agent_id": team_agent_id,
            "event_type": event_type,
            "message": message
        }).execute()

        return True

    except Exception as error:
        logger.warning(
            "Activity logging failed: %s",
            type(error).__name__
        )

        return False


@contextmanager
def live_order_guard(
    user_id,
    team_id,
    user_team_id,
    team_name,
    confirmed
):
    with live_execution_lock(user_id):
        polymarket.require_live_agent_authorization(
            user_id,
            confirmed
        )

        db = get_admin_client()

        result = (
            db.table("user_teams")
            .select("id,is_enabled,daily_trade_cap")
            .eq("id", user_team_id)
            .eq("user_id", user_id)
            .eq("team_name", team_name)
            .eq("owned", True)
            .execute()
        )

        if len(result.data or []) != 1:
            raise HTTPException(
                status_code=403,
                detail="Team ownership could not be verified"
            )

        ownership = result.data[0]

        if ownership.get("is_enabled") is not True:
            raise HTTPException(
                status_code=403,
                detail="This team is disabled"
            )

        polymarket.enforce_live_daily_cap(
            user_id,
            team_id,
            ownership["daily_trade_cap"]
        )

        yield

def execute_live_decision(
    user_id,
    team_id,
    user_team_id,
    team_name,
    market_snapshot,
    final_stance,
    team_duration,
    confirmed,
    creds=None,
    category="crypto"
):
    if final_stance not in ("YES", "NO"):
        return {
            "status": "skipped",
            "mode": "live",
            "reason": "NO_TRADE"
        }

    if not market_snapshot:
        raise HTTPException(
            status_code=400,
            detail="A verified market is required"
        )

    market_slug = market_snapshot["market"]["slug"]

    parameters = polymarket.get_paper_order_parameters(
        market_snapshot,
        final_stance
    )

    if parameters is None:
        return {
            "status": "skipped",
            "mode": "live",
            "reason": "NO_SUITABLE_ORDER_PARAMETERS"
        }

    quantity = parameters["quantity"]
    limit_price = parameters["limit_price"]

    with live_order_guard(
        user_id,
        team_id,
        user_team_id,
        team_name,
        confirmed
    ):
        duration = (
            team_duration
            or market_snapshot["market"].get("horizon")
        )

        if duration in polymarket.WINDOW_SECONDS:
            reason = validate_crypto_paper_order(
                market_slug,
                duration,
                final_stance,
                quantity,
                limit_price,
                creds,
                category
            )

            if reason:
                return {
                    "status": "skipped",
                    "mode": "live",
                    "reason": reason
                }
        else:
            return {
                "status": "skipped",
                "mode": "live",
                "reason": "LIVE_MARKET_NOT_SUPPORTED"
            }

        order = polymarket.place_order(
            user_id=user_id,
            slug=market_slug,
            outcome=final_stance.lower(),
            quantity=quantity,
            limit_price=limit_price,
            team_id=team_id
        )

        return {
            "status": (
                "rejected" if order.get("status") == "rejected"
                else "submitted"
            ),
            "mode": "live",
            "order": order
        }


def execute_paper_decision(
    user_id,
    team_id,
    ownership,
    market_slug,
    final_stance,
    quantity,
    limit_price
):
    if final_stance == "NO_TRADE":
        return {
            "status": "skipped",
            "reason": "NO_TRADE"
        }

    if final_stance not in ("YES", "NO"):
        raise HTTPException(
            status_code=400,
            detail="Invalid final stance"
        )

    if not market_slug:
        raise HTTPException(
            status_code=400,
            detail="A verified market is required"
        )

    if ownership.get("is_enabled") is not True:
        raise HTTPException(
            status_code=403,
            detail="This team is disabled"
        )

    if polymarket.get_mode() != "paper":
        raise HTTPException(
            status_code=403,
            detail="Agent execution requires paper mode"
        )

    polymarket.enforce_paper_daily_cap(
        user_id,
        team_id,
        ownership["daily_trade_cap"]
    )

    order = polymarket.place_order(
        user_id=user_id,
        slug=market_slug,
        outcome=final_stance.lower(),
        quantity=quantity,
        limit_price=limit_price,
        team_id=team_id,
        paper_only=True
    )

    return {
        "status": "submitted",
        "mode": "paper",
        "order": order
    }


def validate_crypto_paper_order(
    market_slug, team_duration, final_stance,
    quantity, limit_price, creds=None, category="crypto"
):
    fresh_market = polymarket.get_market(market_slug)

    if fresh_market.get("status") != "MARKET_STATUS_OPEN":
        return "MARKET_CLOSED"

    terms = fresh_market.get("assetPriceTerms") or {}

    if (
        fresh_market.get("category") != category
        or terms.get("horizon") != team_duration
    ):
        return "MARKET_MISMATCH"

    try:
        window_end = datetime.fromisoformat(
            terms["windowEnd"].replace("Z", "+00:00")
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return "INVALID_WINDOW"

    if datetime.now(timezone.utc) >= window_end:
        return "WINDOW_EXPIRED"

    fresh_book = polymarket.get_book(market_slug, creds=creds)

    levels = polymarket.book_levels(
        fresh_book,
        final_stance.lower(),
        buying=True
    )

    if not levels:
        return "NO_LIQUIDITY"

    if levels[0][0] > limit_price:
        return "PRICE_CHANGED"

    filled, _ = polymarket.walk_book(
        levels, quantity, limit_price, buying=True
    )

    if filled + 1e-9 < quantity:
        return "INSUFFICIENT_LIQUIDITY"

    if datetime.now(timezone.utc) >= window_end:
        return "WINDOW_EXPIRED"

    return None

@router.post("/run")
def run_team(
    details: RunTeamRequest,
    user_id=Depends(get_user_id)
):
    if details.live_execution:
        if details.paper_execution:
            raise HTTPException(
                status_code=400,
                detail="Cannot request paper and live execution together"
            )

        polymarket.require_live_agent_authorization(
            user_id,
            details.live_execution
        )

    db = get_admin_client()
    if details.paper_execution:
        if polymarket.get_mode() != "paper":
                raise HTTPException(
                status_code=403,
                detail="Agent execution requires paper mode"
            )

        if (
            (details.paper_quantity is None)
            != (details.paper_limit_price is None)
        ):
            raise HTTPException(
                status_code=400,
                detail="Provide both order parameters or neither"
            )

        if details.paper_quantity is not None:
            if (
                details.paper_quantity <= 0
                or not 0.01 <= details.paper_limit_price <= 0.99
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid paper quantity or limit price"
                )

    # Find the team in the catalog
    catalog = (
        db.table("teams")
        .select("id,name")
        .eq("id", details.team_id)
        .execute()
    )

    if not catalog.data:
        raise HTTPException(
            status_code=404,
            detail="Team not found"
        )

    team_name = catalog.data[0]["name"]

    TEAM_CATEGORIES = {
        "Climate Betting Team": "climate",
        "Macro Betting Team": "macro",
        "Crypto 5-Minute Team": "crypto",
        "Crypto 15-Minute Team": "crypto",
        "Commodities 15-Minute Team": "finance",
        "Commodities 1-Hour Team": "finance",
        "Politics Betting Team": "politics",
        "Finance Betting Team": "finance",
        "Culture Betting Team": "culture",
        "Technology Betting Team": "technology"
    }

    TEAM_DURATIONS = {
        "Crypto 5-Minute Team": "5m",
        "Crypto 15-Minute Team": "15m",
        "Commodities 15-Minute Team": "15m",
        "Commodities 1-Hour Team": "1h"
    }

    TEAM_ASSETS = {
        "Commodities 15-Minute Team": ("gold", "silver", "wti"),
        "Commodities 1-Hour Team": ("gold", "silver", "wti")
    }

    team_category = TEAM_CATEGORIES.get(team_name)
    team_duration = TEAM_DURATIONS.get(team_name)
    team_assets = TEAM_ASSETS.get(team_name, ("btc", "eth", "sol", "xrp"))

    # Verify that the logged-in user owns the team
    owned = (
        db.table("user_teams")
        .select("id,team_name,is_enabled,daily_trade_cap")
        .eq("user_id", user_id)
        .eq("team_name", team_name)
        .eq("owned", True)
        .execute()
    )

    if not owned.data:
        raise HTTPException(
            status_code=403,
            detail="You do not own this team"
        )

    # Load the preconfigured agents for this team
    agents = (
        db.table("team_agents")
        .select("id,name,role,system_prompt,default_model")
        .eq("team_id", details.team_id)
        .execute()
    ).data

    if not agents:
        raise HTTPException(
            status_code=404,
            detail="This team has no configured agents"
        )

    # Get the user's ownership record ID
    user_team_id = owned.data[0]["id"]

    def waiting_result(next_window_start, seconds_until_next, wait_reason="next_window"):
        return {
            "team_id": details.team_id,
            "team_name": team_name,
            "user_team_id": user_team_id,
            "status": "waiting",
            "wait_reason": wait_reason,
            "duration": team_duration,
            "next_window_start": next_window_start,
            "seconds_until_next": seconds_until_next,
            "final_stance": None,
            "execution": None,
            "agents": []
        }

    if team_duration:
        # crypto teams pick their own coin from the board
        details.market_slug = None
        timing = polymarket.window_timing(team_duration)

        join_until = JOIN_UNTIL_SECONDS.get(team_duration, START_GRACE_SECONDS[team_duration])

        if timing["seconds_since_start"] > join_until:
            return waiting_result(
                timing["next_window_start"],
                timing["seconds_until_next"]
            )

    # Load the user's selected models
    settings = (
        db.table("user_agent_settings")
        .select("team_agent_id,model")
        .eq("user_team_id", user_team_id)
        .execute()
    )

    # Map each agent to its selected model
    selected_models = {
        item["team_agent_id"]: item["model"]
        for item in (settings.data or [])
    }

    # Use the selected model or fall back to the default
    for agent in agents:
        agent["model"] = selected_models.get(
            agent["id"],
            agent["default_model"]
        )

    # Sort agents into their execution order
    agents.sort(
        key=lambda agent: (
            AGENT_ORDER.index(agent["name"])
            if agent["name"] in AGENT_ORDER
            else len(AGENT_ORDER)
        )
    )

    # Assign execution positions
    for position, agent in enumerate(agents, start=1):
        agent["execution_order"] = position

    # Store each agent's response
    results = []

    # Initialize the Polymarket run
    run = polymarket_tools.start_run(
        user_id,
        details.team_id
    )

    # Only allow market research tools for now
    allowed_tools = [
        "search_markets",
        "get_market",
        "get_order_book"
    ]

    tools = polymarket_tools.pick_tools(allowed_tools)

    # Enforce read-only tool permissions
    def execute_tool(name, args):
        if name not in allowed_tools:
            return json.dumps({
                "error": "This tool is not permitted"
            })

        # Restrict market searches to the team's category
        if name == "search_markets" and team_category:
            args = {
                **args,
                "category": team_category
            }

        # Validate individual markets against the team category
        if name in ("get_market", "get_order_book") and team_category:
            market = json.loads(polymarket_tools.run_tool(
                run,
                "get_market",
                {"slug": args.get("slug")}
            ))

            if "error" in market:
                return json.dumps(market)

            if market.get("category") != team_category:
                return json.dumps({
                    "error": "Market does not belong to this team's category"
                })
            if team_duration:
                if market.get("horizon") != team_duration:
                    return json.dumps({
                        "error": "Market duration does not match this team"
                    })

                try:
                    start = datetime.fromisoformat(
                        market["window_start"].replace("Z", "+00:00")
                    )
                    end = datetime.fromisoformat(
                        market["window_end"].replace("Z", "+00:00")
                    )
                except (KeyError, TypeError, ValueError, AttributeError):
                    return json.dumps({
                        "error": "Invalid prediction window"
                    })

                if not start <= datetime.now(timezone.utc) < end:
                    return json.dumps({
                        "error": "Prediction window is not active"
                    })
        return polymarket_tools.run_tool(
            run, name, args
        )

    # Initial context for real market analysis
    context = (
        "Analyze currently available Polymarket markets. "
        "Use the provided tools to retrieve actual market data. "
        "The research agent should identify one market for "
        "the entire team to analyze. "
        "Do not invent market data or external evidence. "
        "Trading is disabled during this run."
    )
    market_snapshot = None
    creds = polymarket.market_data_creds(user_id) if team_duration else None

        # Automatically select a market for categorized teams
    if (
        team_category
        or details.paper_execution
        or details.live_execution
        ) and not details.market_slug:

        suitable_markets = []

        if team_duration:
            board = polymarket.crypto_board(team_duration, creds, team_assets)
            suitable_markets = board["coins"]
            candidates = []
        else:
            candidates = polymarket.list_markets(
                category=team_category,
                limit=50
            )

        for market in candidates:
            if team_category and market.get("category") != team_category:
                continue

            if not market.get("slug"):
                continue

            # Check executable prices and liquidity
            book = polymarket.get_book(market["slug"])

            snapshot = {
                "market": market,
                "order_book": book
            }

            yes_order = polymarket.get_paper_order_parameters(
                snapshot, "YES"
            )

            no_order = polymarket.get_paper_order_parameters(
                snapshot, "NO"
            )

            if yes_order is None or no_order is None:
                continue

            suitable_markets.append(market)
            break

        if not suitable_markets:
            # the new markets or their order books may not be online yet, so retry shortly
            if team_duration:
                latest = polymarket.window_timing(team_duration)

                if latest["seconds_since_start"] <= START_GRACE_SECONDS[team_duration]:
                    return waiting_result(
                        latest["next_window_start"],
                        RETRY_SECONDS,
                        "markets_not_ready"
                    )

            log_activity(
                db,
                user_team_id,
                "system",
                "No suitable markets with sufficient liquidity. Trade skipped."
            )

            return {
                "team_id": details.team_id,
                "team_name": team_name,
                "user_team_id": user_team_id,
                "mode": (
                "live" if details.live_execution
                    else "paper" if details.paper_execution
                    else "read_only"
                ),
                # the dashboard loop needs the window length to know when to try again
                "duration": team_duration,
                "market_slug": None,
                "market_snapshot": None,
                "final_stance": "NO_TRADE",
                "execution": {
                    "status": "skipped",
                    "reason": "NO_SUITABLE_MARKET"
                },
                "agents": []
            }

        if not team_duration:
            details.market_slug = suitable_markets[0]["slug"]

    def load_market_snapshot():
        market = json.loads(execute_tool(
            "get_market",
            {"slug": details.market_slug}
        ))

        order_book = json.loads(execute_tool(
            "get_order_book",
            {"slug": details.market_slug}
        ))

        if (
            not isinstance(market, dict)
            or market.get("slug") != details.market_slug
            or "error" in market
            or order_book is None
            or (
                isinstance(order_book, dict)
                and "error" in order_book
            )
        ):
            raise HTTPException(
                status_code=502,
                detail="Unable to retrieve selected market data"
            )

        market_snapshot = {
            "market": market,
            "order_book": order_book
        }
        if team_duration:
            symbol = market.get("asset_symbol")

            if symbol not in team_assets:
                raise HTTPException(
                    status_code=400,
                    detail="Unsupported cryptocurrency"
                )

        return market_snapshot

    if details.market_slug:
        market_snapshot = load_market_snapshot()

        context = (
            "Analyze only the selected market below. "
            "All four agents must use this same market data. "
            "Do not invent external evidence. "
            "Evaluate the opportunity as if a trade could be placed. "
            "Recommend YES, NO, or NO_TRADE based on the evidence. "
            "Do not recommend NO_TRADE merely because execution "
            "is disabled. The backend controls order execution. "
            "Agents must not directly submit orders.\n\n"
            f"{json.dumps(market_snapshot)}"
        )

        # All agents receive the same market snapshot
        tools = []
    final_stance = None
    trade = None
    board_price = None

    current_time = datetime.now(timezone.utc).isoformat()

    if team_duration:
        history_seconds = polymarket.HISTORY_SECONDS[team_duration]

        context = (
            f"Current UTC time: {current_time}.\n"
            "Each market settles UP if the coin's price at window_end "
            "is at or above price_to_beat, otherwise DOWN.\n"
            "On Polymarket these markets are labeled Yes and No: "
            "YES means UP and NO means DOWN.\n"
            "up_price and down_price are what one share of that side "
            "costs now, it pays $1 if it wins.\n"
            f"move_pct covers the last {history_seconds} seconds and "
            "recent_closes are 5 second closes.\n"
            "This data was pulled from Polymarket by code a moment ago. "
            "It is verified, use it directly.\n\n"
            + json.dumps(
                {"window": timing, "coins": board["coins"]},
                separators=(",", ":")
            )
        )
    else:
        context = (
            f"Current UTC timestamp at analysis start: {current_time}.\n"
            "Use this timestamp when evaluating market deadlines "
            "and remaining time.\n"
            "For Up or Down cryptocurrency markets, use window_end "
            "as the prediction cutoff, not end_date.\n"
            "Follow the official market description and settlement rules.\n"
            "For Up or Down markets, evaluate the reference index "
            "at the end of the prediction window, not whether it "
            "crosses the target at any point during the window.\n"
            "Contract prices represent market expectations, not "
            "verified underlying cryptocurrency prices.\n"
            "All order book bids and offers are quoted for YES.\n"
            "Bids represent orders to buy YES contracts.\n"
            "Offers represent orders to sell YES contracts.\n"
            "Do not describe YES offers as NO offers.\n"
            "Order book volume alone does not establish "
            "underlying cryptocurrency price direction.\n"
            "Evaluate YES and NO independently.\n"
            "Do not treat missing evidence as evidence that an "
            "event or price movement will not occur.\n"
            "Do not assume the current underlying asset price "
            "or recent price movements without verified data.\n\n"
            + context
        )

    log_activity(
        db,
        user_team_id,
        "system",
        f"{team_name} started analysis"
    )

    # Execute each agent in order
    for agent in agents:
        tool_calls = []

        def tracked_tool(name, args):
            result = execute_tool(name, args)

            tool_calls.append({
                "tool": name,
                "arguments": args
            })

            return result

        if team_duration:
            prompt = (
                f"{agent['system_prompt']}\n\n"
                f"Team context:\n{context}"
            )
        else:
            prompt = (
                f"{agent['system_prompt']}\n\n"
                f"Team context:\n{context}\n\n"
                "Use the available market research tools when needed. "
                "Analyze the same market as the previous agents. "
                "If market data is unavailable, clearly state that. "
                "Do not execute any trades."
            )
        if team_duration and agent["name"] == "Decision & Execution Agent":
            example_coin = board["coins"][0]["coin"] if board["coins"] else "BTC"
            prompt += (
                "\n\nEnd with exactly one line in this format and "
                "nothing after it:\n"
                "FINAL_TRADE: <COIN> <UP or DOWN>\n"
                f"Example: FINAL_TRADE: {example_coin} UP"
            )
        elif agent["name"] == "Decision & Execution Agent":
            prompt += (
                "\n\nExplain your reasoning, then end your "
                "response with exactly one of these lines:\n"
                "FINAL_STANCE: YES\n"
                "FINAL_STANCE: NO\n"
                "FINAL_STANCE: NO_TRADE\n"
                "Do not add anything after the final stance."
            )
        response = ask_model(
            user_id=user_id,
            model=agent["model"],
            prompt=prompt,
            tools=tools,
            run_tool=tracked_tool,
            # crypto runs race the window clock, so thinking is set to low.
            # Sonnet can't turn thinking off, and a small max_tokens gets used up by it
            max_tokens=2000 if team_duration else None,
            reasoning_effort="low" if team_duration else None
        )
        if team_duration and agent["name"] == "Decision & Execution Agent":
            last_line = (response or "").strip().rsplit("\n", 1)[-1].strip()
            match = re.match(
                r"^FINAL_TRADE:\s*([A-Za-z]+)\s+(UP|DOWN)$",
                last_line,
                re.IGNORECASE
            )

            if match and match.group(1).upper() in board["slugs"]:
                trade = {
                    "coin": match.group(1).upper(),
                    "direction": match.group(2).upper()
                }
            else:
                favorite = board["coins"][0]
                trade = {
                    "coin": favorite["coin"],
                    "direction": (
                        "UP" if favorite["up_price"] >= favorite["down_price"]
                        else "DOWN"
                    )
                }
                log_activity(
                    db,
                    user_team_id,
                    "system",
                    "Decision was unclear, followed the market favorite"
                )

            final_stance = "YES" if trade["direction"] == "UP" else "NO"
            details.market_slug = board["slugs"][trade["coin"]]
            chosen = next(c for c in board["coins"] if c["coin"] == trade["coin"])
            board_price = chosen["up_price" if trade["direction"] == "UP" else "down_price"]

            # fetched directly, the tool wrappers look the market up again on every call
            # and the extra calls were tripping Polymarket's rate limit
            try:
                market_snapshot = {
                    "market": polymarket_tools.market_details(details.market_slug),
                    "order_book": polymarket.get_book(details.market_slug, creds=creds)
                }
            except HTTPException:
                market_snapshot = None
        elif agent["name"] == "Decision & Execution Agent":
            last_line = (response or "").strip().rsplit("\n", 1)[-1].strip()

            valid_stances = {
                "FINAL_STANCE: YES": "YES",
                "FINAL_STANCE: NO": "NO",
                "FINAL_STANCE: NO_TRADE": "NO_TRADE"
            }

            final_stance = valid_stances.get(last_line)
        results.append({
            "agent_id": agent["id"],
            "name": agent["name"],
            "model": agent["model"],
            "execution_order": agent["execution_order"],
            "tool_calls": tool_calls,
            "response": response
        })

        # Pass the response to the following agents
        context += f"\n\n{agent['name']}:\n{response}"
        log_activity(
            db,
            user_team_id,
            "completed",
            f"{agent['name']} completed analysis",
            team_agent_id=agent["id"]
        )

    execution = None

    # the chosen coin's market couldn't be loaded, so there is nothing safe to trade
    if team_duration and market_snapshot is None:
        execution = {
            "status": "skipped",
            "mode": "live" if details.live_execution else "paper",
            "reason": "MARKET_UNAVAILABLE"
        }
        log_activity(
            db,
            user_team_id,
            "system",
            f"{execution['mode'].capitalize()} "
            f"execution skipped: {execution['reason']}"
        )
        return {
            "team_id": details.team_id,
            "team_name": team_name,
            "user_team_id": user_team_id,
            "mode": (
                "live" if details.live_execution
                else "paper" if details.paper_execution
                else "read_only"
            ),
            "market_slug": details.market_slug,
            "market_snapshot": None,
            "final_stance": final_stance,
            "execution": execution,
            "trade": trade,
            "agents": results
        }
    
    # Verify the prediction window has not expired
    if team_duration and market_snapshot:
        window_end = datetime.fromisoformat(
            market_snapshot["market"]["window_end"].replace(
                "Z", "+00:00"
            )
        )

        if datetime.now(timezone.utc) >= window_end:
            final_stance = "NO_TRADE"

            log_activity(
                db,
                user_team_id,
                "system",
                "Prediction window expired during analysis"
            )

    # the book from before the agents ran is stale by now, so size the order from a new one
    if (
        team_duration
        and final_stance in ("YES", "NO")
        and market_snapshot
        and (details.paper_execution or details.live_execution)
    ):
        skip_reason = None
        try:
            book = polymarket.get_book(market_snapshot["market"]["slug"], creds=creds)
        except HTTPException:
            skip_reason = "MARKET_UNAVAILABLE"
        else:
            market_snapshot["order_book"] = book
            levels = polymarket.book_levels(book, final_stance.lower(), buying=True)
            if levels and board_price is not None and abs(levels[0][0] - board_price) > PRICE_MOVED_LIMIT:
                skip_reason = "PRICE_MOVED"

        if skip_reason:
            execution = {
                "status": "skipped",
                "mode": "live" if details.live_execution else "paper",
                "reason": skip_reason
            }

    if execution is None and details.paper_execution:
        latest_ownership = (
            db.table("user_teams")
            .select("id,is_enabled,daily_trade_cap")
            .eq("id", user_team_id)
            .eq("user_id", user_id)
            .eq("owned", True)
            .execute()
        )

        if not latest_ownership.data:
            raise HTTPException(
                status_code=403,
                detail="Team ownership could not be verified"
            )

        if market_snapshot is None:
            raise HTTPException(
                status_code=400,
                detail="A verified market is required"
            )

        quantity = details.paper_quantity
        limit_price = details.paper_limit_price

        # Automatically determine simulated order parameters
        if final_stance in ("YES", "NO") and quantity is None:
            parameters = polymarket.get_paper_order_parameters(
                market_snapshot,
                final_stance
            )

            if parameters is None:
                raise HTTPException(
                    status_code=409,
                    detail="No suitable paper order parameters"
                )

            quantity = parameters["quantity"]
            limit_price = parameters["limit_price"]
        # Revalidate the market before submitting a paper order
        if team_duration and final_stance in ("YES", "NO"):
            fresh_market = polymarket.get_market(
                market_snapshot["market"]["slug"]
            )

            if fresh_market.get("status") != "MARKET_STATUS_OPEN":
                raise HTTPException(
                    status_code=409,
                    detail="Market is no longer open"
                )

            terms = fresh_market.get("assetPriceTerms") or {}

            if (
                fresh_market.get("category") != team_category
                or terms.get("horizon") != team_duration
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Market category or duration mismatch"
                )

            try:
                window_end = datetime.fromisoformat(
                    terms["windowEnd"].replace("Z", "+00:00")
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                raise HTTPException(
                    status_code=409,
                    detail="Invalid prediction window"
                )

            if datetime.now(timezone.utc) >= window_end:
                raise HTTPException(
                    status_code=409,
                    detail="Prediction window has expired"
                )

            # Retrieve a fresh order book
            fresh_book = polymarket.get_book(
                market_snapshot["market"]["slug"], creds=creds
            )

            levels = polymarket.book_levels(
                fresh_book,
                final_stance.lower(),
                buying=True
            )

            if not levels:
                raise HTTPException(
                    status_code=409,
                    detail="No available liquidity"
                )

            # Never increase the previously determined limit price
        fresh_ownership = (
            db.table("user_teams")
            .select("id, team_name, is_enabled, daily_trade_cap")
            .eq("id", user_team_id)
            .eq("user_id", user_id)
            .eq("owned", True)
            .execute()
        )

        if not fresh_ownership.data:
            raise HTTPException(
                status_code=403,
                detail="Team ownership no longer exists"
            )

        ownership = fresh_ownership.data[0]
        
        skip_reason = None

        if team_duration and final_stance in ("YES", "NO"):
            skip_reason = validate_crypto_paper_order(
                market_slug=market_snapshot["market"]["slug"],
                team_duration=team_duration,
                final_stance=final_stance,
                quantity=quantity,
                limit_price=limit_price,
                creds=creds,
                category=team_category
            )

        if skip_reason:
            execution = {
                "status": "skipped",
                "mode": "paper",
                "reason": skip_reason
            }
        else:
            execution = execute_paper_decision(
                user_id=user_id,
                team_id=details.team_id,
                ownership=ownership,
                market_slug=details.market_slug,
                final_stance=final_stance,
                quantity=quantity,
                limit_price=limit_price
            )
    elif execution is None and details.live_execution:
        execution = execute_live_decision(
            user_id=user_id,
            team_id=details.team_id,
            user_team_id=user_team_id,
            team_name=team_name,
            market_snapshot=market_snapshot,
            final_stance=final_stance,
            team_duration=team_duration,
            confirmed=details.live_execution,
            creds=creds,
            category=team_category
        )
    if execution is not None:
        if execution["status"] == "submitted":
            log_activity(
                db,
                user_team_id,
                "trade",
                "Live order submitted"
                if execution.get("mode") == "live"
                else "Paper order submitted (simulation only)"
            )
        elif execution["status"] == "skipped":
            log_activity(
                db,
                user_team_id,
                "system",
                f"{execution.get('mode', 'paper').capitalize()} "
                f"execution skipped: {execution.get('reason', 'UNKNOWN')}"
            )
    if trade:
        summary = f"Trade: {trade['coin']} {trade['direction']}"
    else:
        summary = f"Final stance: {final_stance or 'INVALID'}"

    log_activity(
        db,
        user_team_id,
        "completed",
        f"{team_name} finished. {summary}"
    )
    return {
        "team_id": details.team_id,
        "team_name": team_name,
        "user_team_id": user_team_id,
        "mode": (
            "live" if details.live_execution
            else "paper" if details.paper_execution
            else "read_only"
        ),
        "market_slug": details.market_slug,
        "market_snapshot": market_snapshot,
        "final_stance": final_stance,
        "execution": execution,
        **({"trade": trade} if trade else {}),
        "agents": results
    }


@router.post("/run-owned/{user_team_id}")
def run_owned_team(
    user_team_id: UUID,
    user_id=Depends(get_user_id),
    request_body: RunOwnedTeamRequest | None = None
):
    db = get_admin_client()

    # Verify that the user owns this particular team
    owned = (
        db.table("user_teams")
        .select("id, team_name, is_enabled, owned")
        .eq("id", str(user_team_id))
        .eq("user_id", user_id)
        .eq("owned", True)
        .execute()
    )

    if not owned.data:
        raise HTTPException(
            status_code=404,
            detail="Purchased team not found"
        )

    team = owned.data[0]

    # Don't permit runs for disabled teams
    if not team["is_enabled"]:
        raise HTTPException(
            status_code=403,
            detail="Enable the team before running it"
        )

    # Resolve the purchased team's catalog definition
    catalog = (
        db.table("teams")
        .select("id")
        .eq("name", team["team_name"])
        .execute()
    )

    if len(catalog.data or []) != 1:
        raise HTTPException(
            status_code=409,
            detail="Team catalog mapping is invalid"
        )

# Enable automatic execution in paper mode only
    live_requested = (
        request_body.live_execution
        if request_body is not None
        else False
    )

    request = RunTeamRequest(
        team_id=catalog.data[0]["id"],
        paper_execution=(
            polymarket.get_mode() == "paper"
            and not live_requested
        ),
        live_execution=live_requested
    )

    result = run_team(
        details=request,
        user_id=user_id
    )

    execution = result.get("execution") or {}

    if execution.get("status") == "submitted":
        try:
            polymarket.snapshot_portfolio(user_id)
            result["portfolio_snapshot_saved"] = True
        except Exception as error:
            logger.warning(
                "Portfolio snapshot failed: %s",
                type(error).__name__
            )
            result["portfolio_snapshot_saved"] = False

    return result
