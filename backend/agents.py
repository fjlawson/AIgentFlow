import json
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
    confirmed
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

        if duration in ("5m", "15m"):
            reason = validate_crypto_paper_order(
                market_slug,
                duration,
                final_stance,
                quantity,
                limit_price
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
    quantity, limit_price
):
    fresh_market = polymarket.get_market(market_slug)

    if fresh_market.get("status") != "MARKET_STATUS_OPEN":
        return "MARKET_CLOSED"

    terms = fresh_market.get("assetPriceTerms") or {}

    if (
        fresh_market.get("category") != "crypto"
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

    fresh_book = polymarket.get_book(market_slug)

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
        "Politics Betting Team": "politics",
        "Finance Betting Team": "finance",
        "Culture Betting Team": "culture",
        "Technology Betting Team": "technology"
    }

    TEAM_DURATIONS = {
        "Crypto 5-Minute Team": "5m",
        "Crypto 15-Minute Team": "15m"
    }

    team_category = TEAM_CATEGORIES.get(team_name)
    team_duration = TEAM_DURATIONS.get(team_name)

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

        # Automatically select a market for categorized teams
    if (
        team_category
        or details.paper_execution
        or details.live_execution
        ) and not details.market_slug:

        if team_duration:
            candidates = polymarket.list_crypto_duration_markets(
                team_duration
            )
        else:
            candidates = polymarket.list_markets(
                category=team_category,
                limit=50
            )

        suitable_markets = []

        for market in candidates:
            if team_category and market.get("category") != team_category:
                continue

            if not market.get("slug"):
                continue

            # Avoid crypto markets approaching expiration
            if team_duration:
                try:
                    window_end = datetime.fromisoformat(
                        market["window_end"].replace("Z", "+00:00")
                    )
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue

                remaining = (
                    window_end - datetime.now(timezone.utc)
                ).total_seconds()

                if remaining < 120:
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
                "market_slug": None,
                "market_snapshot": None,
                "final_stance": "NO_TRADE",
                "execution": {
                    "status": "skipped",
                    "reason": "NO_SUITABLE_MARKET"
                },
                "agents": []
            }

        details.market_slug = suitable_markets[0]["slug"]

    if details.market_slug:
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

            if symbol not in ("btc", "eth", "sol", "xrp"):
                raise HTTPException(
                    status_code=400,
                    detail="Unsupported cryptocurrency"
                )

            market_snapshot["asset_price_history"] = (
                polymarket.get_asset_price_history(symbol)
            )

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

    current_time = datetime.now(timezone.utc).isoformat()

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

        prompt = (
            f"{agent['system_prompt']}\n\n"
            f"Team context:\n{context}\n\n"
            "Use the available market research tools when needed. "
            "Analyze the same market as the previous agents. "
            "If market data is unavailable, clearly state that. "
            "Do not execute any trades."
        )
        if agent["name"] == "Decision & Execution Agent":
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
            run_tool=tracked_tool
        )
        if agent["name"] == "Decision & Execution Agent":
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

    if details.paper_execution:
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
                fresh_market.get("category") != "crypto"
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
                market_snapshot["market"]["slug"]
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
                limit_price=limit_price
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
    elif details.live_execution:
        execution = execute_live_decision(
            user_id=user_id,
            team_id=details.team_id,
            user_team_id=user_team_id,
            team_name=team_name,
            market_snapshot=market_snapshot,
            final_stance=final_stance,
            team_duration=team_duration,
            confirmed=details.live_execution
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
    log_activity(
        db,
        user_team_id,
        "completed",
        f"{team_name} finished. Final stance: "
        f"{final_stance or 'INVALID'}"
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
