import json
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from datetime import datetime, timezone
from uuid import UUID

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

@router.post("/run")
def run_team(
    details: RunTeamRequest,
    user_id=Depends(get_user_id)
):
    db = get_admin_client()
    if details.paper_execution:
        if not details.market_slug:
            raise HTTPException(
                status_code=400,
                detail="Paper execution requires a selected market"
            )

        if (
            details.paper_quantity is None
            or details.paper_quantity <= 0
            or details.paper_limit_price is None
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

        context = (
            "Analyze only the selected market below. "
            "All four agents must use this same market data. "
            "Do not invent external evidence. "
            "Trading is disabled.\n\n"
            f"{json.dumps(market_snapshot)}"
        )

        # All agents receive the same market snapshot
        tools = []
    final_stance = None

    current_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    context = (
        f"Current date (UTC): {current_date}.\n"
        "Use this date when evaluating market deadlines "
        "and remaining time.\n\n"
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

        execution = execute_paper_decision(
            user_id=user_id,
            team_id=details.team_id,
            ownership=latest_ownership.data[0],
            market_slug=market_snapshot["market"]["slug"],
            final_stance=final_stance,
            quantity=details.paper_quantity,
            limit_price=details.paper_limit_price
        )
    if execution is not None:
        if execution["status"] == "submitted":
            log_activity(
                db,
                user_team_id,
                "trade",
                "Paper order submitted (simulation only)"
            )
        elif execution["status"] == "skipped":
            log_activity(
                db,
                user_team_id,
                "system",
                "Paper execution skipped: NO_TRADE"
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
            "paper" if details.paper_execution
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
    user_id=Depends(get_user_id)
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

    # Run research only; no orders are placed
    request = RunTeamRequest(
        team_id=catalog.data[0]["id"],
        paper_execution=False
    )

    return run_team(
        details=request,
        user_id=user_id
    )
