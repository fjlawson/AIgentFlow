import os

import httpx
import stripe

#from fastapi.middleware.cors import CORSMiddleware #delete after test (reece)

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from uuid import UUID
from supabase import create_client
from supabase_auth.errors import AuthApiError

from database import SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY
from admin import router as admin_router #from admin.py
from openrouter import router as openrouter_router
from polymarket import router as polymarket_router
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from agents import router as agents_router #from agents.py

app = FastAPI(title="AIgentFlow API")


# Authentication dependency
security = HTTPBearer()

# Allow the local frontend to communicate with FastAPI
#app.add_middleware(
#    CORSMiddleware,
#    allow_origins=[
#        "http://localhost:5500",
#        "http://127.0.0.1:5500"
#    ],
#    allow_credentials=False,
#    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
#    allow_headers=["Authorization", "Content-Type", "Accept"]
#)

# Register backend routes
app.include_router(admin_router)
app.include_router(openrouter_router)
app.include_router(polymarket_router)
app.include_router(agents_router)




stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY")

# Fixed demonstration price: $10.00
DEMO_TEAM_PRICE_CENTS = 1000
# stand-ins until the marketplace has real teams. prices are in cents, and they live
# here instead of the page so a user can't edit the price in their browser
MOCK_TEAMS = {
    "polymarket-betting": {
        "name": "Polymarket Betting Team",
        "price": 0
    },
    "crypto-5m": {
        "name": "Crypto 5-Minute Team",
        "price": 999
    },
    "crypto-15m": {
        "name": "Crypto 15-Minute Team",
        "price": 999
    }
}

#allowed agent models, can change when verified what AI models we are using
ALLOWED_AGENT_MODELS = {
    "openai/gpt-4o",
    "openai/gpt-4o-mini",
    "openai/gpt-4.1-mini",
    "google/gemini-2.5-flash-lite",
    "anthropic/claude-haiku-4.5"
}

class LoginRequest(BaseModel):
    email: str
    password: str


class RegisterRequest(BaseModel):
    username: str
    email: str
    password: str


class CheckoutRequest(BaseModel):
    team_id: str

class UpdateTeamCapRequest(BaseModel):
    daily_trade_cap: int = Field(
        ge = 0,
        le = 50, 
        strict = True
    )

class UpdateTeamStatusRequest(BaseModel):
    is_enabled: bool = Field(strict = True)

class UpdateAgentModelRequest(BaseModel):
    model : str = Field(min_length = 1, max_length = 150)

@app.get("/")
def root():
    return {
        "message": "AIgentFlow backend is running",
        "supabase": "configured"
    }

# Verifies current user for admin verification. Returns user info
@app.get("/users/me")
def get_current_user_info(
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    token = credentials.credentials

    client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        auth_response = client.auth.get_user(token)
        auth_user = auth_response.user
    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not auth_user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    # Query as the authenticated user so Supabase Row-Level Security
    # policies apply to this user's request.
    client.postgrest.auth(token)

    profile_response = (
        client.table("profiles")
        .select("username, role")
        .eq("id", auth_user.id)
        .maybe_single()
        .execute()
    )

    profile = profile_response.data

    if not profile:
        raise HTTPException(
            status_code=404,
            detail="User profile not found"
        )

    return {
        "id": auth_user.id,
        "username": (
            profile.get("username")
            or (auth_user.user_metadata or {}).get("username")
        ),
        "role": profile.get("role", "user")
    }

@app.post("/login")
def login(credentials: LoginRequest):
    try:
        auth_client = create_client(
            SUPABASE_URL,
            SUPABASE_PUBLISHABLE_KEY
        )

        auth_response = auth_client.auth.sign_in_with_password({
            "email": credentials.email,
            "password": credentials.password
        })

        user = auth_response.user
        session = auth_response.session

        if not user or not session:
            raise HTTPException(
                status_code=401,
                detail="Invalid email or password"
            )

        admin_client = create_client(
            SUPABASE_URL,
            SUPABASE_SECRET_KEY
        )

        ban_response = (
            admin_client.table("bans")
            .select("id,user_id,reason,end_time,is_active")
            .eq("user_id", user.id)
            .eq("is_active", True)
            .execute()
        )

        now = datetime.now(timezone.utc)
        active_ban = None

        for ban in ban_response.data or []:
            end_time = ban.get("end_time")

            # A null end_time represents a permanent ban.
            if end_time is None:
                active_ban = ban
                break

            try:
                parsed_end_time = datetime.fromisoformat(
                    end_time.replace("Z", "+00:00")
                )
            except (TypeError, ValueError):
                print(
                    "Invalid ban end_time:",
                    ban.get("id"),
                    repr(end_time)
                )
                continue

            # Ensure a timestamp without timezone information is treated
            # consistently. Ideally the database column is timestamptz.
            if parsed_end_time.tzinfo is None:
                parsed_end_time = parsed_end_time.replace(
                    tzinfo=timezone.utc
                )

            if parsed_end_time > now:
                active_ban = ban
                break

        if active_ban is not None:
            end_time = active_ban.get("end_time")
            reason = (active_ban.get("reason") or "No reason provided")

            # Format the string into a datetime object (timezone-aware) - Only runs for temp bans
            if end_time is not None:
                dt = datetime.fromisoformat(end_time)
                end_time_formatted = dt.strftime("%A, %B %d, %Y at %I:%M %p")

            if end_time is not None:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Your account is temporarily banned until "
                        f"{end_time_formatted}. Reason: {reason}"
                    )
                )
            else:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Your account is permanently banned. "
                        f"Reason: {reason}"
                    )
                )

        return {
            "message": "Login successful",
            "user_id": user.id,
            "username": (
                user.user_metadata or {}
            ).get("username"),
            "access_token": session.access_token
        }

    except HTTPException:
        raise

    except AuthApiError as error:
        print(
            "Supabase authentication error:",
            error.code,
            error.message
        )

        if error.code == "email_not_confirmed":
            raise HTTPException(
                status_code=401,
                detail="Please confirm your email before logging in"
            )

        raise HTTPException(
            status_code=401,
            detail="Invalid email or password"
        )

    except Exception as error:
        print(
            "Unexpected login error:",
            type(error).__name__,
            repr(error)
        )

        raise HTTPException(
            status_code=500,
            detail="Unable to complete login right now"
        )

@app.post("/register")
def register(details: RegisterRequest):
    client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        # username goes in the user's metadata so login can hand it back for the navbar
        response = client.auth.sign_up({
            "email": details.email,
            "password": details.password,
            "options": {"data": {"username": details.username}}
        })
    except AuthApiError as error:
        raise HTTPException(status_code=400, detail=error.message)

    # session is empty when Supabase has email confirmation turned on
    return {
        "message": "Account created",
        "user_id": response.user.id,
        "username": details.username,
        "access_token": response.session.access_token if response.session else None
    }


@app.get("/teams")
def get_teams(
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    token = credentials.credentials

    headers = {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Authorization": f"Bearer {token}"
    }

    response = httpx.get(
        f"{SUPABASE_URL}/rest/v1/teams",
        headers=headers,
        params={"select": "*"}
    )

    if response.status_code != 200:
        raise HTTPException(
            status_code=response.status_code,
            detail="Unable to retrieve teams"
        )

    return response.json()

# get the teams the user purchased
@app.get("/my-teams")
def my_teams(
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    token = credentials.credentials

    # check who is logged in
    client = create_client(SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY)

    try:
        user = client.auth.get_user(token).user
    except AuthApiError:
        raise HTTPException(status_code=401, detail="Please log in again")

    if not user:
        raise HTTPException(status_code=401, detail="Please log in again")

    # get the user's purchased teams
    db = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)

    result = (
        db.table("user_teams")
        .select("id, team_name, owned, daily_trade_cap, is_enabled")
        .eq("user_id", user.id)
        .eq("owned",True)

    .execute()
    )

    teams = []

    for item in result.data or []:
        teams.append({
            "id" : item["id"],
            "name" : item["team_name"],
            "daily_trade_cap" : item["daily_trade_cap"],
            "is_enabled" : item["is_enabled"]
        })
        
    return teams
    

@app.patch("/my-teams/{user_team_id}/cap")
def update_team_cap(
    user_team_id: UUID,
    settings: UpdateTeamCapRequest,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    #Authenticate the logged in user
    client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )
    #Creat SupeBase client for backend database operations
    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )
    try:
        user = client.auth.get_user(
            credentials.credentials
        ).user
    except AuthApiError:
        raise HTTPException(
            status_code = 401,
            detail = "Please log in again"
        )
    if not user:
        raise HTTPException(
            status_code = 401,
            detail = "Please log in again"
        )

    #Update only a team owned by the authenticated user
    result = (
        db.table("user_teams")
        .update({"daily_trade_cap": settings.daily_trade_cap})
        .eq("id",str(user_team_id))
        .eq("user_id", user.id)
        .eq("owned", True)
        .execute()
    )
    
    if not result.data:
        raise HTTPException(
            status_code=404,
            detail="Owned team not found."
        )

    updated_team = result.data[0]

    return {
        "id": updated_team["id"],
        "daily_trade_cap" : updated_team["daily_trade_cap"]
    }



@app.get("/marketplace/teams")
def get_marketplace_teams():

    # Connect to Supabase using the server-side client
    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Retrieve active teams from the catalog
    result = (
        db.table("teams")
        .select("id, name, description, is_active")
        .eq("is_active", True)
        .order("name")
        .execute()
    )

    return result.data or []



@app.patch("/my-teams/{user_team_id}/status")
def update_team_status(
    user_team_id: UUID,
    settings: UpdateTeamStatusRequest,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # Identify the authenticated user
    client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        user = client.auth.get_user(
            credentials.credentials
        ).user

    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    # Backend only database client
    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Only update an owned team belonging to this user
    result = (
        db.table("user_teams")
        .update({
            "is_enabled": settings.is_enabled
        })
        .eq("id", str(user_team_id))
        .eq("user_id", user.id)
        .eq("owned", True)
        .execute()
    )

    if not result.data:
        raise HTTPException(
            status_code=404,
            detail="Owned team not found"
        )

    updated_team = result.data[0]

    return {
        "id": updated_team["id"],
        "is_enabled": updated_team["is_enabled"]
    }


@app.get("/my-teams/{user_team_id}/agents")
def get_team_agents(
    user_team_id: UUID,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # Step 1: Identify the logged-in user
    client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        user = client.auth.get_user(
            credentials.credentials
        ).user
    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    # Step 2: Create the backend database client
    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Step 3: Verify this user owns the requested team
    owned = (
        db.table("user_teams")
        .select("id, team_name")
        .eq("id", str(user_team_id))
        .eq("user_id", user.id)
        .eq("owned", True)
        .execute()
    )

    if not owned.data:
        raise HTTPException(
            status_code=404,
            detail="Owned team not found"
        )

    team_name = owned.data[0]["team_name"]

    # Step 4: Find the matching catalog team
    catalog = (
        db.table("teams")
        .select("id")
        .eq("name", team_name)
        .execute()
    )

    if len(catalog.data or []) != 1:
        raise HTTPException(
            status_code=409,
            detail="Team catalog mapping is missing or ambiguous"
        )

    catalog_team_id = catalog.data[0]["id"]

    # Step 5: Load the team's predefined agents
    agents = (
        db.table("team_agents")
        .select("id, name, role, default_model")
        .eq("team_id", catalog_team_id)
        .execute()
    )

    # Step 6: Load this user's model selections
    settings = (
        db.table("user_agent_settings")
        .select("team_agent_id, model")
        .eq("user_team_id", str(user_team_id))
        .execute()
    )

    # Create a lookup of saved models
    selected_models = {
        item["team_agent_id"]: item["model"]
        for item in (settings.data or [])
    }

    # Step 7: Build the response
    result = []

    for agent in agents.data or []:
        result.append({
            "id": agent["id"],
            "name": agent["name"],
            "role": agent["role"],
            "model": selected_models.get(
                agent["id"],
                agent["default_model"]
            )
        })

    return result


@app.put("/my-teams/{user_team_id}/agents/{agent_id}/model")
def update_agent_model(
    user_team_id: UUID,
    agent_id: UUID,
    settings: UpdateAgentModelRequest,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # 1. Verify the user's authentication token
    auth_client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        user = auth_client.auth.get_user(
            credentials.credentials
        ).user
    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    # 2. Validate the selected model
    if settings.model not in ALLOWED_AGENT_MODELS:
        raise HTTPException(
            status_code=422,
            detail="Unsupported AI model"
        )

    # 3. Connect to Supabase from the backend
    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # 4. Verify ownership of the purchased team
    owned = (
        db.table("user_teams")
        .select("id, team_name")
        .eq("id", str(user_team_id))
        .eq("user_id", user.id)
        .eq("owned", True)
        .execute()
    )

    if not owned.data:
        raise HTTPException(
            status_code=404,
            detail="Owned team not found"
        )

    # 5. Find the catalog team
    catalog = (
        db.table("teams")
        .select("id")
        .eq("name", owned.data[0]["team_name"])
        .execute()
    )

    if len(catalog.data or []) != 1:
        raise HTTPException(
            status_code=409,
            detail="Team catalog mapping is invalid"
        )

    catalog_team_id = catalog.data[0]["id"]

    # 6. Verify the agent belongs to this team
    agent = (
        db.table("team_agents")
        .select("id")
        .eq("id", str(agent_id))
        .eq("team_id", catalog_team_id)
        .execute()
    )

    if not agent.data:
        raise HTTPException(
            status_code=404,
            detail="Agent not found in this team"
        )

    # 7. Save the model selection
    result = (
        db.table("user_agent_settings")
        .upsert(
            {
                "user_team_id": str(user_team_id),
                "team_agent_id": str(agent_id),
                "model": settings.model
            },
            on_conflict="user_team_id,team_agent_id"
        )
        .execute()
    )

    if not result.data:
        raise HTTPException(
            status_code=500,
            detail="Unable to save model selection"
        )

    return {
        "team_agent_id": str(agent_id),
        "model": result.data[0]["model"]
    }



@app.get("/portfolio/history")
def get_portfolio_history(
    mode: str = "paper",
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # Validate portfolio mode
    if mode not in ("paper", "live"):
        raise HTTPException(
            status_code=422,
            detail="Invalid portfolio mode"
        )

    # Authenticate the user
    client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        user = client.auth.get_user(
            credentials.credentials
        ).user

    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    # Backend-only Supabase client
    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Retrieve the user's latest 100 snapshots
    result = (
        db.table("portfolio_snapshots")
        .select("cash, positions_value, total, taken_at")
        .eq("user_id", user.id)
        .eq("mode", mode)
        .order("taken_at", desc=True)
        .limit(100)
        .execute()
    )

    # Reverse so the oldest snapshot appears first
    return list(reversed(result.data or []))


# Retrieve the authenticated user's recent trading orders
@app.get("/activity/recent")
def get_recent_activity(
    mode: str = "paper",
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # Validate requested trading mode
    if mode not in ("paper", "live"):
        raise HTTPException(
            status_code=422,
            detail="Invalid trading mode"
        )

    # Authenticate user
    client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        user = client.auth.get_user(
            credentials.credentials
        ).user
    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    # Backend-only Supabase client
    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Retrieve only the current user's recent orders
    result = (
        db.table("polymarket_orders")
        .select(
            "id, market_slug, outcome, quantity, "
            "filled_quantity, status, created_at"
        )
        .eq("user_id", user.id)
        .eq("mode", mode)
        .order("created_at", desc=True)
        .limit(10)
        .execute()
    )

    return result.data or []


@app.get("/activity/feed")
def get_activity_feed(
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # Authenticate the current user
    auth_client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        user = auth_client.auth.get_user(
            credentials.credentials
        ).user
    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Retrieve purchased teams belonging to this user
    owned = (
        db.table("user_teams")
        .select("id, team_name")
        .eq("user_id", user.id)
        .eq("owned", True)
        .execute()
    )

    teams = owned.data or []

    if not teams:
        return []

    team_ids = [team["id"] for team in teams]

    # Retrieve activity for those purchased teams only
    activity = (
        db.table("agent_activity")
        .select(
            "id, user_team_id, team_agent_id, "
            "event_type, message, created_at"
        )
        .in_("user_team_id", team_ids)
        .order("created_at", desc=True)
        .limit(50)
        .execute()
    )

    # Map team IDs to human-readable names
    team_names = {
        team["id"]: team["team_name"]
        for team in teams
    }

    result = []

    for event in activity.data or []:
        result.append({
            "id": event["id"],
            "user_team_id": event["user_team_id"],
            "team_name": team_names.get(
                event["user_team_id"],
                "Unknown Team"
            ),
            "team_agent_id": event["team_agent_id"],
            "event_type": event["event_type"],
            "message": event["message"],
            "created_at": event["created_at"]
        })

    return result

@app.post("/checkout")
def checkout(
    details: CheckoutRequest,
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    # Demo purchases must use Stripe test mode
    if not (stripe.api_key or "").startswith("sk_test_"):
        raise HTTPException(
            status_code=503,
            detail="Stripe test mode is not configured"
        )

    # Authenticate the buyer
    auth_client = create_client(
        SUPABASE_URL,
        SUPABASE_PUBLISHABLE_KEY
    )

    try:
        user = auth_client.auth.get_user(
            credentials.credentials
        ).user
    except AuthApiError:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Please log in again"
        )

    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Find the actual catalog team
    team_result = (
        db.table("teams")
        .select("id, name, is_active")
        .eq("id", details.team_id)
        .eq("is_active", True)
        .execute()
    )

    if not team_result.data:
        raise HTTPException(
            status_code=404,
            detail="Team is unavailable"
        )

    team = team_result.data[0]

    # Prevent purchasing an already owned team
    existing = (
        db.table("user_teams")
        .select("id")
        .eq("user_id", user.id)
        .eq("team_name", team["name"])
        .eq("owned", True)
        .limit(1)
        .execute()
    )

    if existing.data:
        raise HTTPException(
            status_code=409,
            detail="You already own this team"
        )

    # Use a configured frontend URL, not an arbitrary
    # request Origin, for Stripe's return destination
    site = os.getenv("MARKETPLACE_BASE_URL")

    if not site or not (
        site.startswith("https://")
        or site.startswith("http://localhost:")
    ):
        raise HTTPException(
            status_code=503,
            detail="Marketplace return URL is not configured"
        )

    metadata = {
        "user_id": str(user.id),
        "team_id": str(team["id"]),
        "team_name": team["name"]
    # the webhook reads user_id and team_id from metadata to grant the team, so keep these names
    metadata = {
    "user_id": user.id,
    "team_id": details.team_id,
    "team_name": team["name"]
    }

    session = stripe.checkout.Session.create(
        mode="payment",
        line_items=[{
            "price_data": {
                "currency": "usd",
                "product_data": {
                    "name": team["name"]
                },
                "unit_amount": DEMO_TEAM_PRICE_CENTS
            },
            "quantity": 1
        }],
        metadata=metadata,
        payment_intent_data={
            "metadata": metadata
        },
        success_url=(
            f"{site.rstrip('/')}/marketplace.html"
            "?checkout=success"
        ),
        cancel_url=(
            f"{site.rstrip('/')}/marketplace.html"
            "?checkout=canceled"
        )
        # also copy it onto the payment so it shows up on the Payments page in the Stripe dashboard
    **(
        {"payment_intent_data": {"metadata": metadata}}
        if team["price"] > 0 else {}
    ),
        success_url=f"{site}/marketplace.html?checkout=success",
        cancel_url=f"{site}/marketplace.html?checkout=canceled"
    )

    return {"url": session.url}


# getting the payment info from stripe
@app.post("/webhook")
async def stripe_webhook(request: Request):

    body = await request.body()
    signature = request.headers.get("stripe-signature")
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET")

    if not webhook_secret or not signature:
        raise HTTPException(
            status_code=400,
            detail="Webhook configuration missing"
        )

    try:
        event = stripe.Webhook.construct_event(
            body,
            signature,
            webhook_secret
        )
    except (ValueError, stripe.error.SignatureVerificationError):
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook signature or payload"
        )

    # Only process test-mode payment events
    if event.get("livemode", True):
        raise HTTPException(
            status_code=403,
            detail="Live payments are disabled for this demo"
        )

    if event["type"] not in (
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded"
    ):
        return {"status": "ignored"}

    session = event["data"]["object"]

    # Only grant ownership after payment is confirmed
    if session.get("payment_status") != "paid":
        return {"status": "pending"}
        payment_status = session.get("payment_status")

        if payment_status != "paid" and not (
            payment_status == "no_payment_required"
            and session.get("amount_total") == 0
            and session.get("mode") == "payment"
            and session.get("status") == "complete"
        ):
            return {"status": "pending"}

        info = session.get("metadata") or {}
        user_id = info.get("user_id")
        team_id = info.get("team_id") or info.get("team_name")
        team = MOCK_TEAMS.get(team_id)

        if not user_id or not team:
            raise HTTPException(
                status_code=400,
                detail="Missing user or team"
            )

        team_name = team["name"]
      
        # save the purchase to supabase
        try:
            db = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)

    metadata = session.get("metadata") or {}

    user_id = metadata.get("user_id")
    team_id = metadata.get("team_id")
    team_name = metadata.get("team_name")
    session_id = session.get("id")

    if not all((user_id, team_id, team_name, session_id)):
        raise HTTPException(
            status_code=400,
            detail="Missing checkout metadata"
        )

    if session.get("amount_total") != DEMO_TEAM_PRICE_CENTS:
        raise HTTPException(
            status_code=400,
            detail="Unexpected payment amount"
        )

    db = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

    # Validate the purchased catalog team
    team_result = (
        db.table("teams")
        .select("id, name")
        .eq("id", team_id)
        .eq("name", team_name)
        .limit(1)
        .execute()
    )

    if not team_result.data:
        raise HTTPException(
            status_code=400,
            detail="Invalid purchased team"
        )

    try:
        # Save the purchase, keyed by Stripe session ID
        db.table("purchases").upsert(
            {
                "user_id": user_id,
                "team_id": team_id,
                "stripe_session_id": session_id
            },
            on_conflict="stripe_session_id"
        ).execute()

        # Grant ownership of the purchased team
        db.table("user_teams").upsert(
            {
                "user_id": user_id,
                "team_name": team_name,
                "owned": True
            },
            on_conflict="user_id,team_name"
        ).execute()
                "team_name": team_name,
                "stripe_session_id": session["id"]
            }


            db.table("purchases").upsert(
                purchase,
                on_conflict="stripe_session_id"
            ).execute()

            # give the user their team
            owned_team = {
                "user_id": user_id,
                "team_name": team_name,
                "owned": True,
            }

    except Exception:
        # Keep the event retryable; do not log secrets
        print("Failed to persist demo purchase", flush=True)
        raise HTTPException(
            status_code=500,
            detail="Could not save purchase"
        )

    return {"status": "received"}