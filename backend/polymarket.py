import base64
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from openrouter import get_user_id, get_fernet, get_admin_client

router = APIRouter(prefix="/polymarket", tags=["Polymarket"])

GATEWAY_URL = "https://gateway.polymarket.us"
API_URL = "https://api.polymarket.us"

# hard cap on one order, checked in code so the AI can't talk its way past it
MAX_TRADE_DOLLARS = 10

# crypto up/down teams always trade this much per run
CRYPTO_TRADE_DOLLARS = 5
WINDOW_SECONDS = {"5m": 300, "15m": 900, "1h": 3600}
# how far back the board looks for the price move, longer windows get a longer look
HISTORY_SECONDS = {"5m": 60, "15m": 180, "1h": 600}


class SaveKeyRequest(BaseModel):
    key_id: str
    secret_key: str


def get_mode():
    return "live" if os.getenv("POLYMARKET_MODE", "paper").lower() == "live" else "paper"


def get_paper_cash():
    return float(os.getenv("PAPER_STARTING_CASH", "50"))


# public market data, no key needed
def public_get(path, params=None):
    # a crypto run makes a burst of calls, so a rate limit gets a short wait and a retry before giving up
    for wait in (1, 2, None):
        try:
            response = httpx.get(f"{GATEWAY_URL}{path}", params=params, timeout=15)
        except httpx.RequestError:
            raise HTTPException(status_code=502, detail="Couldn't reach Polymarket")

        if response.status_code != 429 or wait is None:
            break
        time.sleep(wait)

    if response.status_code == 429:
        raise HTTPException(status_code=502, detail="Polymarket is rate limiting us, try again shortly")
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="Polymarket couldn't load that market data")
    return response.json()



def find_credentials(user_id):
    result = (
        get_admin_client().table("api_keys")
        .select("encrypted_key")
        .eq("user_id", user_id)
        .eq("provider", "polymarket")
        .execute()
    )

    if result.data:
        try:
            decrypted = get_fernet().decrypt(
                result.data[0]["encrypted_key"].encode()
            )
        except InvalidToken:
            raise HTTPException(
                status_code=400,
                detail="Your saved key can't be read. Please save it again"
            )

        return json.loads(decrypted)

    raise HTTPException(
        status_code=400,
        detail="Add your own Polymarket API key in Settings before trading"
    )


# only for reading prices, orders always use the user's own key
def market_data_creds(user_id):
    try:
        return find_credentials(user_id)
    except HTTPException:
        pass

    key_id = os.getenv("POLYMARKET_KEY_ID")
    secret_key = os.getenv("POLYMARKET_SECRET_KEY")
    if key_id and secret_key:
        return {"key_id": key_id, "secret_key": secret_key}
    return None


def require_live_agent_authorization(user_id, confirmed):
    if confirmed is not True:
        raise HTTPException(
            status_code=403,
            detail="Explicit live trading authorization is required"
        )

    if get_mode() != "live":
        raise HTTPException(
            status_code=403,
            detail="Live trading mode is not enabled"
        )

    if os.getenv("ALLOW_LIVE_AGENT_EXECUTION", "false").lower() != "true":
        raise HTTPException(
            status_code=403,
            detail="Automatic live trading is disabled"
        )

    return find_credentials(user_id)

def signed_request(creds, method, path, params=None, body=None):
    secret = base64.b64decode(creds["secret_key"])
    # some tools export 64 bytes (seed plus public key), only the first 32 are the seed
    private_key = Ed25519PrivateKey.from_private_bytes(secret[:32])

    timestamp = str(int(time.time() * 1000))
    # the path is signed without its query string
    signature = private_key.sign(f"{timestamp}{method}{path}".encode())
    headers = {
        "X-PM-Access-Key": creds["key_id"],
        "X-PM-Timestamp": timestamp,
        "X-PM-Signature": base64.b64encode(signature).decode()
    }

    # only reads are retried, repeating a POST could place an order twice
    for wait in ((1, 2, None) if method == "GET" else (None,)):
        try:
            response = httpx.request(
                method, f"{API_URL}{path}", headers=headers, params=params, json=body, timeout=15
            )
        except httpx.RequestError:
            raise HTTPException(status_code=502, detail="Couldn't reach Polymarket")

        if response.status_code != 429 or wait is None:
            break
        time.sleep(wait)

    # a bad Polymarket key isn't the user's login failing, so it can't be a 401 from us
    if response.status_code == 401:
        raise HTTPException(status_code=400, detail="Polymarket rejected the saved key")
    if response.status_code == 429:
        raise HTTPException(status_code=429, detail="Polymarket is rate limiting us, try again shortly")
    if not 200 <= response.status_code < 300:
        try:
            message = response.json().get("message")
        except ValueError:
            message = None
        raise HTTPException(status_code=502, detail=message or "Polymarket couldn't run that request")

    # cancels come back with an empty body
    return response.json() if response.content else {}


def side_price(market, long):
    for side in market["marketSides"]:
        # a side with no orders on it comes back without a price
        if side["long"] == long and side.get("price"):
            return float(side["price"])


def list_markets(category=None, limit=20, offset=0):
    params = {
        "limit": limit,
        "offset": offset,
        "active": "true",
        "closed": "false"
    }
    if category:
        params["categories"] = category

    markets = []
    for market in public_get("/v1/markets", params)["markets"]:
        if market["status"] != "MARKET_STATUS_OPEN":
            continue
        markets.append({
            "slug": market["slug"],
            "question": market["question"],
            # many markets share one question, the title says which team or company this one is
            "title": market.get("title"),
            "category": market["category"],
            "yes_price": side_price(market, True),
            "no_price": side_price(market, False),
            "end_date": market.get("endDate"),
            "horizon": (market.get("assetPriceTerms") or {}).get("horizon"),
            "window_start": (market.get("assetPriceTerms") or {}).get("windowStart"),
            "window_end": (market.get("assetPriceTerms") or {}).get("windowEnd"),
            "price_to_beat": (market.get("assetPriceTerms") or {}).get("priceToBeat"),
            "index_symbol": (market.get("assetPriceTerms") or {}).get("indexSymbol"),
            "asset_symbol": ((market.get("assetPriceTerms") or {}).get("asset") or {}).get("symbol")
        })
    return markets

def list_crypto_duration_markets(duration):
    if duration not in ("5m", "15m"):
        raise ValueError("Unsupported market duration")

    page_size = 500
    max_pages = 4
    pattern = f"-updown-{duration}-"

    for page in range(max_pages):
        markets = list_markets(
            category="crypto",
            limit=page_size,
            offset=page * page_size
        )

        now = datetime.now(timezone.utc)
        matches = []

        for market in markets:
            if market.get("category") != "crypto":
                continue

            if market.get("horizon") != duration:
                continue

            if pattern not in market.get("slug", "").lower():
                continue

            try:
                start = datetime.fromisoformat(
                    market["window_start"].replace("Z", "+00:00")
                )
                end = datetime.fromisoformat(
                    market["window_end"].replace("Z", "+00:00")
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue

            if not start <= now < end:
                continue

            matches.append(market)

        if matches:
            return matches

    return []


PRICE_HISTORY_ASSETS = {
    "btc": "crypto:btc",
    "eth": "crypto:eth",
    "sol": "crypto:sol",
    "xrp": "crypto:xrp",
    "gold": "commodity:gold",
    "silver": "commodity:silver",
    "wti": "commodity:wti"
}


def get_asset_price_history(symbol, seconds=60):
    if symbol not in PRICE_HISTORY_ASSETS:
        raise ValueError("Unsupported cryptocurrency")

    data = public_get(
        "/v1/asset-prices/history",
        {
            "assets": PRICE_HISTORY_ASSETS[symbol],
            "from": int(time.time()) - seconds,
            "to": 0,
            "bucket": "ASSET_PRICE_BUCKET_5S"
        }
    )
    for series in data.get("series", []):
        for candle in series.get("candles", []):
            candle["timestamp_utc"] = datetime.fromtimestamp(
                candle["timestamp"],
                tz=timezone.utc
            ).isoformat()
    series = data.get("series", [])

    if not series or not series[0].get("candles"):
        raise HTTPException(
            status_code=502,
            detail="No asset price history available"
        )

    latest_timestamp = max(
        candle["timestamp"]
        for candle in series[0]["candles"]
    )

    data_age = time.time() - latest_timestamp

    if not 0 <= data_age <= 20:
        raise HTTPException(
            status_code=502,
            detail="Asset price data is stale or invalid"
        )
    return {
        "symbol": symbol,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "series": data.get("series", [])
    }

# windows start on exact multiples of their length in UTC epoch seconds
def window_timing(duration, now=None):
    length = WINDOW_SECONDS[duration]
    now = now or datetime.now(timezone.utc)
    start = int(now.timestamp()) // length * length

    def to_iso(seconds):
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()

    return {
        "duration": duration,
        "window_start": to_iso(start),
        "window_end": to_iso(start + length),
        "next_window_start": to_iso(start + length),
        "seconds_since_start": int(now.timestamp()) - start,
        "seconds_until_next": start + length - int(now.timestamp())
    }


def fetch_book(slug, creds=None):
    path = f"/v1/markets/{slug}/book"
    # the public gateway is cached and lags, worst early in a window
    book = (signed_request(creds, "GET", path) if creds else public_get(path))["marketData"]
    return {
        "slug": slug,
        "bids": sorted(
            [{"price": float(b["px"]["value"]), "qty": float(b["qty"])} for b in book.get("bids", [])],
            key=lambda level: -level["price"]
        ),
        "offers": sorted(
            [{"price": float(o["px"]["value"]), "qty": float(o["qty"])} for o in book.get("offers", [])],
            key=lambda level: level["price"]
        )
    }


def get_book(slug, depth=5, creds=None):
    book = fetch_book(slug, creds)
    return {"slug": slug, "bids": book["bids"][:depth], "offers": book["offers"][:depth]}


COIN_SLUG_PREFIXES = {
    "btc": "cpc-btc",
    "eth": "cpceth-eth",
    "sol": "cpcsol-sol",
    "xrp": "cpcxrp-xrp",
    "gold": "cpausp-gold",
    "silver": "cpagsp-silver",
    "wti": "cpwtif-wti"
}


# up/down slugs are named after their window start, like cpc-btc-updown-5m-2026-12-04-0200z,
# so looking them up by name is 4 small calls instead of paging through every crypto market
def current_crypto_market(symbol, duration):
    start = datetime.fromisoformat(window_timing(duration)["window_start"])
    slug = f"{COIN_SLUG_PREFIXES[symbol]}-updown-{duration}-{start:%Y-%m-%d-%H%M}z"

    try:
        market = get_market(slug)
    except HTTPException:
        return None

    if market["status"] != "MARKET_STATUS_OPEN":
        return None

    terms = market.get("assetPriceTerms") or {}
    return {
        "slug": slug,
        "price_to_beat": terms.get("priceToBeat"),
        "window_end": terms.get("windowEnd"),
        "minimum_quantity": market.get("minimumTradeQty")
    }


# one pass over the coins in the current window, so the agents get verified numbers instead of fetching them
def crypto_board(duration, creds=None, symbols=("btc", "eth", "sol", "xrp")):
    history_seconds = HISTORY_SECONDS[duration]

    coins = []
    slugs = {}
    for symbol in symbols:
        market = current_crypto_market(symbol, duration)
        # price_to_beat can be missing for a moment right at the window start
        if not market or not market.get("price_to_beat"):
            continue

        # a brand new market is listed a few seconds before its book loads
        try:
            book = get_book(market["slug"], creds=creds)
        except HTTPException:
            continue

        snapshot = {"market": market, "order_book": book}
        up = get_paper_order_parameters(snapshot, "YES")
        down = get_paper_order_parameters(snapshot, "NO")
        if not up or not down:
            continue

        try:
            history = get_asset_price_history(symbol, seconds=history_seconds)
        except HTTPException:
            continue

        candles = sorted(history["series"][0]["candles"], key=lambda c: c["timestamp"])
        closes = [float(c["close"]) for c in candles]
        price_to_beat = float(market["price_to_beat"]["value"])
        latest = closes[-1]
        window_end = datetime.fromisoformat(market["window_end"].replace("Z", "+00:00"))

        coins.append({
            "coin": symbol.upper(),
            "seconds_left": int((window_end - datetime.now(timezone.utc)).total_seconds()),
            "price_to_beat": price_to_beat,
            "latest_price": latest,
            "gap_usd": round(latest - price_to_beat, 2),
            "gap_pct": round((latest - price_to_beat) / price_to_beat * 100, 4),
            "move_pct": round((closes[-1] - closes[0]) / closes[0] * 100, 4),
            "up_price": book_levels(book, "yes", buying=True)[0][0],
            "down_price": book_levels(book, "no", buying=True)[0][0],
            "recent_closes": closes[-12:]
        })
        slugs[symbol.upper()] = market["slug"]

    return {"coins": coins, "slugs": slugs}


def market_snapshot(category=None, limit=10):
    params = {"limit": limit, "active": "true", "closed": "false"}
    if category:
        params["categories"] = category

    lines = []
    for market in public_get("/v1/markets", params)["markets"]:
        if market["status"] != "MARKET_STATUS_OPEN":
            continue
        bid = market.get("bestBidQuote", {}).get("value", "n/a")
        ask = market.get("bestAskQuote", {}).get("value", "n/a")
        lines.append(
            f"{market['question']}: {market.get('title')} (slug: {market['slug']}) "
            f"yes {side_price(market, True)}, no {side_price(market, False)}, "
            f"best bid {bid}, best ask {ask}"
        )
    return "\n".join(lines)


def get_market(slug):
    markets = public_get("/v1/markets", {"slug": slug})["markets"]
    if not markets:
        raise HTTPException(status_code=404, detail="That market doesn't exist")
    return markets[0]


def current_yes_price(slug, creds=None):
    path = f"/v1/markets/{slug}/bbo"
    # the public bbo answers 404 for crypto up/down markets, the logged-in one works
    data = signed_request(creds, "GET", path) if creds else public_get(path)
    return float(data["marketData"]["currentPx"]["value"])


# the book is quoted for YES, so NO levels are flipped to 1 - price. returned best price first
def book_levels(book, outcome, buying):
    # buying yes eats offers, selling yes eats bids, and no is the mirror image
    use_offers = (outcome == "yes") == buying
    levels = book["offers"] if use_offers else book["bids"]
    if outcome == "no":
        return [(round(1 - level["price"], 4), level["qty"]) for level in levels]
    return [(level["price"], level["qty"]) for level in levels]


# takes levels while the price is still fine for the limit, returns (filled, average price)
def get_paper_order_parameters(market_snapshot, final_stance):
    if final_stance not in ("YES", "NO"):
        return None

    market = market_snapshot["market"]
    book = market_snapshot["order_book"]

    levels = book_levels(
        book,
        final_stance.lower(),
        buying=True
    )

    if not levels:
        return None

    price = levels[0][0]

    if not 0.01 <= price <= 0.99:
        return None

    # 2 cents of room so a book that moves a little still fills
    limit = round(min(price + 0.02, 0.99), 2)

    minimum = market.get("minimum_quantity") or 1

    # round down so the order never costs more than the dollar amount
    if minimum >= 1:
        quantity = math.floor(CRYPTO_TRADE_DOLLARS / limit)
    else:
        quantity = math.floor(CRYPTO_TRADE_DOLLARS / limit * 100 + 1e-9) / 100

    if quantity < minimum:
        return None

    filled, _ = walk_book(levels, quantity, limit, buying=True)
    if filled < quantity:
        return None

    return {
        "quantity": quantity,
        "limit_price": limit
    }

def walk_book(levels, quantity, limit, buying):
    filled = 0
    cost = 0
    for price, qty in levels:
        if (buying and price > limit) or (not buying and price < limit):
            break
        take = min(qty, quantity - filled)
        filled += take
        cost += take * price
        if filled >= quantity:
            break
    return filled, (cost / filled if filled else None)


# Polymarket quotes every order in the YES price, even buys of NO (confirmed with a real order),
# so a NO price of 0.63 goes out as 0.37 and fills come back the same way
def exchange_price(outcome, price):
    return price if outcome == "yes" else round(1 - price, 4)


def map_state(state):
    if state == "ORDER_STATE_FILLED":
        return "filled"
    if state == "ORDER_STATE_PARTIALLY_FILLED":
        return "partial"
    if state == "ORDER_STATE_CANCELED":
        return "canceled"
    if state == "ORDER_STATE_EXPIRED":
        return "expired"
    if state == "ORDER_STATE_REJECTED":
        return "rejected"
    # new and the pending states are all still waiting
    return "open"


def order_updates(order, outcome):
    avg = (order.get("avgPx") or {}).get("value")
    if avg and float(avg):
        avg = exchange_price(outcome, float(avg))
    return {
        "status": map_state(order["state"]),
        "filled_quantity": float(order.get("cumQuantity") or 0),
        # an unfilled order comes back with "0.0000", which isn't a real price
        "avg_fill_price": float(avg) if avg and float(avg) else None
    }

def orders_today(user_id, team_id, mode):
    start_of_day = datetime.now(timezone.utc).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0
    )

    result = (
        get_admin_client().table("polymarket_orders")
        .select("id", count="exact")
        .eq("user_id", user_id)
        .eq("team_id", team_id)
        .eq("mode", mode)
        .gt("quantity", 0)
        .neq("status", "rejected")
        .gte("created_at", start_of_day.isoformat())
        .execute()
    )

    if result.count is None:
        raise HTTPException(
            status_code=502,
            detail="Unable to verify daily order count"
        )

    return result.count

def paper_orders_today(user_id, team_id):
    return orders_today(user_id, team_id, "paper")


def live_orders_today(user_id, team_id):
    return orders_today(user_id, team_id, "live")


def enforce_live_daily_cap(user_id, team_id, daily_cap):
    if type(daily_cap) is not int or not 0 <= daily_cap <= 200:
        raise HTTPException(
            status_code=400,
            detail="Invalid daily trade cap"
        )

    if daily_cap == 0:
        raise HTTPException(
            status_code=403,
            detail="Daily trade cap is set to zero"
        )

    if live_orders_today(user_id, team_id) >= daily_cap:
        raise HTTPException(
            status_code=403,
            detail="Daily live trade cap reached"
        )

def enforce_paper_daily_cap(user_id, team_id, daily_cap):
    if type(daily_cap) is not int or not 0 <= daily_cap <= 200:
        raise HTTPException(
            status_code=400,
            detail="Invalid daily trade cap"
        )

    if daily_cap == 0:
        raise HTTPException(
            status_code=403,
            detail="Daily trade cap is set to zero"
        )

    if paper_orders_today(user_id, team_id) >= daily_cap:
        raise HTTPException(
            status_code=403,
            detail="Daily trade cap reached"
        )

def live_available_cash(user_id):
    creds = find_credentials(user_id)

    response = signed_request(
        creds,
        "GET",
        "/v1/account/balances"
    )

    for balance in response.get("balances", []):
        if balance.get("currency") == "USD":
            try:
                cash = float(balance["buyingPower"])

                if math.isfinite(cash) and cash >= 0:
                    return cash

            except (KeyError, TypeError, ValueError):
                break

    raise HTTPException(
        status_code=502,
        detail="Unable to verify available live funds"
    )

def preview_live_order(user_id, order_body):
    creds = find_credentials(user_id)

    response = signed_request(
        creds,
        "POST",
        "/v1/order/preview",
        body={"request": order_body}
    )

    order = response.get("order")

    if not isinstance(order, dict) or not order:
        raise HTTPException(
            status_code=502,
            detail="Unable to verify order preview"
        )

    return order


def ensure_no_unconfirmed_live_orders(user_id):
    result = (
        get_admin_client().table("polymarket_orders")
        .select("id")
        .eq("user_id", user_id)
        .eq("mode", "live")
        .eq("status", "open")
        .is_("exchange_order_id", "null")
        .limit(1)
        .execute()
    )

    if result.data:
        raise HTTPException(
            status_code=409,
            detail=(
                "A previous live order is awaiting confirmation. "
                "Reconcile it before placing another order."
            )
        )

def place_order(
    user_id,
    slug,
    outcome,
    quantity,
    limit_price,
    team_id=None,
    expires_in_minutes=60,
    *,
    paper_only=False
):
    mode = get_mode()

    if paper_only and mode != "paper":
        raise HTTPException(
            status_code=403,
            detail="Only paper trading is permitted for this request"
        )

    if outcome not in ("yes", "no"):
        raise HTTPException(
            status_code=422,
            detail="Outcome must be yes or no"
        )

    market = get_market(slug)

    if market["status"] != "MARKET_STATUS_OPEN":
        raise HTTPException(
            status_code=400,
            detail="That market isn't open for trading"
        )

    tick = market.get("orderPriceMinTickSize") or 0.01
    price = round(round(limit_price / tick) * tick, 4)

    if not 0.01 <= price <= 0.99:
        raise HTTPException(
            status_code=400,
            detail="Price must be between 0.01 and 0.99"
        )

    min_qty = market.get("minimumTradeQty") or 1

    if min_qty >= 1:
        quantity = math.floor(quantity)
    else:
        quantity = math.floor(quantity * 100 + 1e-9) / 100

    if quantity < min_qty:
        raise HTTPException(
            status_code=400,
            detail=f"The smallest order for this market is {min_qty}"
        )

    order_cost = round(quantity * price, 6)

    if mode == "live":
        fee_reserve = math.ceil(
            quantity * 0.0695 * 0.25 * 100
        ) / 100

        order_cost = round(order_cost + fee_reserve, 6)

    if order_cost > MAX_TRADE_DOLLARS:
        raise HTTPException(
            status_code=400,
            detail=f"One order can't cost more than ${MAX_TRADE_DOLLARS}"
        )

    if mode == "paper":
        if order_cost > paper_available_cash(user_id):
            raise HTTPException(
                status_code=400,
                detail="Insufficient available paper funds"
            )

    elif mode == "live":
        if order_cost > live_available_cash(user_id):
            raise HTTPException(
                status_code=400,
                detail="Insufficient available live funds"
            )



    # agents would otherwise keep adding to the same market every run
    if has_stake(user_id, slug, mode = mode):
        raise HTTPException(
            status_code=400,
            detail="You already have a position or open order in this market. Close it before buying more."
        )


    row = {
        "user_id": user_id,
        "team_id": team_id,
        "mode": mode,
        "market_slug": slug,
        "outcome": outcome,
        "quantity": quantity,
        "limit_price": price,
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=expires_in_minutes)).isoformat()
    }


    if mode == "live":
        ensure_no_unconfirmed_live_orders(user_id)

        creds = find_credentials(user_id)
        db = get_admin_client()

        # Record the order before contacting the exchange.
        row["status"] = "open"
        row["exchange_order_id"] = None

        pending = db.table("polymarket_orders").insert(
            row
        ).execute().data[0]

        try:
            created = signed_request(
                creds,
                "POST",
                "/v1/orders",
                body={
                    "marketSlug": slug,
                    "intent": (
                        "ORDER_INTENT_BUY_LONG"
                        if outcome == "yes"
                        else "ORDER_INTENT_BUY_SHORT"
                    ),
                    "type": "ORDER_TYPE_LIMIT",
                    "price": {
                        "value": str(exchange_price(outcome, price)),
                        "currency": "USD"
                    },
                    "quantity": quantity,
                    "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
                    "manualOrderIndicator":
                        "MANUAL_ORDER_INDICATOR_AUTOMATIC"
                }
            )
        except HTTPException:
            raise HTTPException(
                status_code=502,
                detail="Order submission uncertain. Reconciliation required."
            )

        exchange_id = created.get("id")

        if not exchange_id:
            raise HTTPException(
                status_code=502,
                detail="Missing exchange order ID. Reconciliation required."
            )

        saved = (
            db.table("polymarket_orders")
            .update({"exchange_order_id": exchange_id})
            .eq("id", pending["id"])
            .eq("user_id", user_id)
            .execute()
        ).data[0]

        try:
            order = signed_request(
                creds,
                "GET",
                f"/v1/order/{exchange_id}"
            )["order"]
        except HTTPException:
            return saved

        return (
            db.table("polymarket_orders")
            .update(order_updates(order, outcome))
            .eq("id", pending["id"])
            .eq("user_id", user_id)
            .execute()
        ).data[0]


        creds = find_credentials(user_id)
        created = signed_request(creds, "POST", "/v1/orders", body={
            "marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_LONG" if outcome == "yes" else "ORDER_INTENT_BUY_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": str(exchange_price(outcome, price)), "currency": "USD"},
            "quantity": quantity,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC"
        })
        row["exchange_order_id"] = created["id"]
        row["status"] = "open"
        # the order is already live at this point, so save it even if the status check fails
        try:
            order = signed_request(creds, "GET", f"/v1/order/{created['id']}")["order"]
            row.update(order_updates(order, outcome))
        except HTTPException:
            pass
    else:
        levels = book_levels(fetch_book(slug, market_data_creds(user_id)), outcome, True)
        filled, avg = walk_book(levels, quantity, price, True)
        row["filled_quantity"] = filled
        row["avg_fill_price"] = avg
        row["status"] = "filled" if filled >= quantity else "partial" if filled else "open"

    result = get_admin_client().table("polymarket_orders").insert(row).execute()
    return result.data[0]


def sync_orders(user_id):
    db = get_admin_client()
    rows = (
        db.table("polymarket_orders")
        .select("*")
        .eq("user_id", user_id)
        .in_("status", ["open", "partial"])
        .execute()
    ).data

    updated = []
    for row in rows:
        if row["mode"] == "live" and not row.get("exchange_order_id"):
            continue

        expired = datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc)
        changes = {}

        if row["mode"] == "live":
            creds = find_credentials(user_id)
            if expired:
                signed_request(
                    creds, "POST", f"/v1/order/{row['exchange_order_id']}/cancel",
                    body={"marketSlug": row["market_slug"]}
                )
                changes["status"] = "expired"
            else:
                order = signed_request(creds, "GET", f"/v1/order/{row['exchange_order_id']}")["order"]
                changes = order_updates(order, row["outcome"])
        elif expired:
            changes["status"] = "expired"
        else:
            levels = book_levels(fetch_book(row["market_slug"]), row["outcome"], True)
            left = row["quantity"] - row["filled_quantity"]
            filled, avg = walk_book(levels, left, row["limit_price"], True)
            if filled:
                total = row["filled_quantity"] + filled
                old_cost = row["filled_quantity"] * (row["avg_fill_price"] or 0)
                changes["filled_quantity"] = total
                changes["avg_fill_price"] = (old_cost + filled * avg) / total
                changes["status"] = "filled" if total >= row["quantity"] else "partial"

        changes["updated_at"] = datetime.now(timezone.utc).isoformat()
        result = db.table("polymarket_orders").update(changes).eq("id", row["id"]).execute()
        updated.append(result.data[0])

    return updated


def paper_positions(user_id):
    rows = (
        get_admin_client().table("polymarket_orders")
        .select("market_slug, outcome, filled_quantity, avg_fill_price")
        .eq("user_id", user_id)
        .eq("mode", "paper")
        .neq("filled_quantity", 0)
        .execute()
    ).data

    # paper closes are saved as rows with a negative quantity, so plain sums give the net position and cash spent
    positions = {}
    spent = 0
    for row in rows:
        key = (row["market_slug"], row["outcome"])
        positions[key] = positions.get(key, 0) + row["filled_quantity"]
        spent += row["filled_quantity"] * row["avg_fill_price"]
    return positions, spent

def paper_available_cash(user_id):
    _, spent = paper_positions(user_id)

    orders = (
        get_admin_client().table("polymarket_orders")
        .select("quantity, filled_quantity, limit_price")
        .eq("user_id", user_id)
        .eq("mode", "paper")
        .in_("status", ["open", "partial"])
        .execute()
    ).data

    reserved = sum(
        max(0, order["quantity"] - (order["filled_quantity"] or 0))
        * order["limit_price"]
        for order in orders
    )

    return round(get_paper_cash() - spent - reserved, 6)

def close_position(user_id, slug):
    if get_mode() == "live":
        return signed_request(find_credentials(user_id), "POST", "/v1/order/close-position", body={"marketSlug": slug})

    positions, _ = paper_positions(user_id)
    book = fetch_book(slug)
    saved = []
    for (position_slug, outcome), quantity in positions.items():
        if position_slug != slug or quantity <= 0:
            continue
        # limit 0 means sell at whatever the bids pay
        filled, avg = walk_book(book_levels(book, outcome, False), quantity, 0, False)
        if not filled:
            continue
        result = get_admin_client().table("polymarket_orders").insert({
            "user_id": user_id,
            "mode": "paper",
            "market_slug": slug,
            "outcome": outcome,
            "quantity": -quantity,
            "limit_price": 0,
            "filled_quantity": -filled,
            "avg_fill_price": avg,
            "status": "filled",
            "expires_at": datetime.now(timezone.utc).isoformat()
        }).execute()
        saved.append(result.data[0])

    if not saved:
        raise HTTPException(status_code=400, detail="There's no position to close in that market")
    return saved


def market_name(slug):
    # crypto slugs look like cpceth-eth-updown-5m-2026-12-04-0300z
    parts = slug.split("-")
    if len(parts) > 3 and parts[2] == "updown":
        return f"{parts[1].upper()} Up/Down {parts[3]}"
    return slug


def log_settlement(db, user_id, team_id, message):
    # the feed is keyed by the user's team row, which is matched by name
    team = db.table("teams").select("name").eq("id", team_id).execute().data
    if not team:
        return
    owned = (
        db.table("user_teams").select("id")
        .eq("user_id", user_id).eq("team_name", team[0]["name"]).eq("owned", True)
        .execute().data
    )
    if owned:
        db.table("agent_activity").insert({
            "user_team_id": owned[0]["id"],
            "event_type": "trade",
            "message": message
        }).execute()


def final_yes_payout(market):
    if market["status"] == "MARKET_STATUS_RESOLVED":
        # outcomePrices is ["yes payout", "no payout"], 1 for the winner and 0 for the loser
        return float(json.loads(market["outcomePrices"])[0])

    # up/down windows post their final price right after closing, but the official payout can take 25 minutes
    terms = market.get("assetPriceTerms") or {}
    final, start = terms.get("settlementPrice"), terms.get("priceToBeat")
    if market["status"] == "MARKET_STATUS_RESOLVING" and final and start:
        return 1.0 if float(final["value"]) >= float(start["value"]) else 0.0
    return None


def settle_finished_positions(user_id):
    db = get_admin_client()
    mode = get_mode()
    rows = (
        db.table("polymarket_orders")
        .select("id, team_id, market_slug, outcome, filled_quantity, avg_fill_price")
        .eq("user_id", user_id)
        .eq("mode", mode)
        .is_("result", "null")
        .gt("filled_quantity", 0)
        .execute()
    ).data

    groups = {}
    for row in rows:
        groups.setdefault((row["market_slug"], row["outcome"]), []).append(row)

    open_paper = paper_positions(user_id)[0] if mode == "paper" else {}
    settled = []
    for (slug, outcome), orders in groups.items():
        try:
            market = get_market(slug)
        except HTTPException:
            continue
        yes_payout = final_yes_payout(market)
        if yes_payout is None:
            continue
        payout = yes_payout if outcome == "yes" else 1 - yes_payout
        result = "won" if payout > 0.5 else "lost"
        quantity = sum(o["filled_quantity"] for o in orders)
        profit = sum(o["filled_quantity"] * (payout - (o["avg_fill_price"] or 0)) for o in orders)

        # polymarket pays out live wins itself, so only paper needs the cash put back
        still_open = open_paper.get((slug, outcome), 0)
        if mode == "paper" and still_open > 0:
            db.table("polymarket_orders").insert({
                "user_id": user_id,
                "team_id": orders[0]["team_id"],
                "mode": "paper",
                "market_slug": slug,
                "outcome": outcome,
                "quantity": -still_open,
                "limit_price": payout,
                "filled_quantity": -still_open,
                "avg_fill_price": payout,
                "status": "filled",
                "result": result,
                "expires_at": datetime.now(timezone.utc).isoformat()
            }).execute()

        db.table("polymarket_orders").update({"result": result}).in_("id", [o["id"] for o in orders]).execute()

        side = ("Up" if outcome == "yes" else "Down") if "-updown-" in slug else outcome.upper()
        sign = "+" if profit >= 0 else "-"
        message = f"{market_name(slug)} {side} {result}: {sign}${abs(profit):.2f}"
        if orders[0]["team_id"]:
            log_settlement(db, user_id, orders[0]["team_id"], message)
        settled.append({"market_slug": slug, "outcome": outcome, "quantity": quantity, "result": result, "profit": round(profit, 4)})

    return settled


def live_positions(creds):
    found = {}
    cursor = None
    while True:
        data = signed_request(creds, "GET", "/v1/portfolio/positions", params={"cursor": cursor} if cursor else None)
        found.update(data.get("positions") or {})
        cursor = data.get("nextCursor")
        if data.get("eof") or not cursor:
            return found


def has_stake(user_id, slug, mode=None):
    mode = mode if mode is not None else get_mode()
    open_orders = (
        get_admin_client().table("polymarket_orders")
        .select("id")
        .eq("user_id", user_id)
        .eq("market_slug", slug)
        .eq("mode", mode)
        .in_("status", ["open", "partial"])
        .execute()
    ).data
    if open_orders:
        return True

    if mode == "live":
        position = live_positions(find_credentials(user_id)).get(slug)
        return bool(position) and float(position["netPositionDecimal"]) != 0
    positions, _ = paper_positions(user_id)
    return any(position_slug == slug and quantity > 0 for (position_slug, _), quantity in positions.items())


def last_fill_price(user_id, slug, outcome):
    rows = (
        get_admin_client().table("polymarket_orders")
        .select("avg_fill_price")
        .eq("user_id", user_id)
        .eq("market_slug", slug)
        .eq("outcome", outcome)
        .not_.is_("avg_fill_price", "null")
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data
    return float(rows[0]["avg_fill_price"]) if rows else 0


def get_portfolio(user_id):
    mode = get_mode()
    owned = {}
    creds = None

    if mode == "live":
        creds = find_credentials(user_id)
        balances = signed_request(creds, "GET", "/v1/account/balances")["balances"]
        # currentBalance goes up when a NO is bought (it counts the YES sale), buyingPower doesn't
        cash = next(b["buyingPower"] for b in balances if b["currency"] == "USD")
        for slug, position in live_positions(creds).items():
            net = float(position["netPositionDecimal"])
            if net:
                owned[(slug, "yes" if net > 0 else "no")] = abs(net)
    else:
        positions, spent = paper_positions(user_id)
        cash = get_paper_cash() - spent
        owned = {key: qty for key, qty in positions.items() if abs(qty) > 0.000001}

    positions = []
    for (slug, outcome), quantity in owned.items():
        try:
            yes_price = current_yes_price(slug, creds)
            price = yes_price if outcome == "yes" else round(1 - yes_price, 4)
        except HTTPException:
            # a missing price (like a paper crypto market) shouldn't fail the whole portfolio
            price = last_fill_price(user_id, slug, outcome)
        positions.append({
            "slug": slug,
            "outcome": outcome,
            "quantity": quantity,
            "price": price,
            "value": round(quantity * price, 4)
        })

    positions_value = round(sum(p["value"] for p in positions), 4)
    return {
        "mode": mode,
        "cash": round(cash, 4),
        "positions_value": positions_value,
        "total": round(cash + positions_value, 4),
        "positions": positions
    }


def snapshot_portfolio(user_id):
    portfolio = get_portfolio(user_id)
    result = get_admin_client().table("portfolio_snapshots").insert({
        "user_id": user_id,
        "mode": portfolio["mode"],
        "cash": portfolio["cash"],
        "positions_value": portfolio["positions_value"],
        "total": portfolio["total"]
    }).execute()
    return result.data[0]


@router.get("/key")
def get_key_status(user_id=Depends(get_user_id)):
    result = (
        get_admin_client().table("api_keys")
        .select("user_id")
        .eq("user_id", user_id)
        .eq("provider", "polymarket")
        .execute()
    )
    # only says if a key exists, the key itself never goes back to the browser
    return {"saved": bool(result.data), "mode": get_mode()}


@router.post("/key")
def save_key(details: SaveKeyRequest, user_id=Depends(get_user_id)):
    key_id = details.key_id.strip()
    secret_key = details.secret_key.strip()
    if not key_id or not secret_key:
        raise HTTPException(status_code=422, detail="Please enter both the key ID and the secret key")

    fernet = get_fernet()
    creds = {"key_id": key_id, "secret_key": secret_key}

    try:
        signed_request(creds, "GET", "/v1/account/balances")
    except HTTPException as error:
        if error.status_code == 400:
            raise HTTPException(status_code=400, detail="Polymarket didn't accept that key")
        raise
    except ValueError:
        # the secret wasn't valid base64 or the wrong length
        raise HTTPException(status_code=400, detail="Polymarket didn't accept that key")

    (
        get_admin_client().table("api_keys")
        .upsert({
            "user_id": user_id,
            "provider": "polymarket",
            "encrypted_key": fernet.encrypt(json.dumps(creds).encode()).decode(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        })
        .execute()
    )

    return {"saved": True}


@router.get("/markets")
def get_markets(category: str = None, user_id=Depends(get_user_id)):
    return list_markets(category)


@router.get("/portfolio")
def portfolio(user_id=Depends(get_user_id)):
    result = get_portfolio(user_id)
    db = get_admin_client()

    # snapshots from the other mode would make the change meaningless
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    old = (
        db.table("portfolio_snapshots").select("total")
        .eq("user_id", user_id).eq("mode", result["mode"]).lte("taken_at", day_ago)
        .order("taken_at", desc=True).limit(1).execute().data
    )
    if not old:
        # nothing that old yet, so compare against the very first snapshot
        old = (
            db.table("portfolio_snapshots").select("total")
            .eq("user_id", user_id).eq("mode", result["mode"])
            .order("taken_at").limit(1).execute().data
        )

    change = result["total"] - old[0]["total"] if old else 0
    result["day_change"] = round(change, 4)
    result["day_change_pct"] = round(change / old[0]["total"] * 100, 2) if old and old[0]["total"] else 0
    return result


@router.get("/portfolio/history")
def portfolio_history(days: int = 30, user_id=Depends(get_user_id)):
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    result = (
        get_admin_client().table("portfolio_snapshots")
        .select("taken_at, total")
        .eq("user_id", user_id)
        .eq("mode", get_mode())
        .gte("taken_at", since)
        # supabase caps a request at 1000 rows, so take the newest ones and flip them back to oldest first
        .order("taken_at", desc=True)
        .limit(1000)
        .execute()
    )
    return list(reversed(result.data))


@router.post("/orders/sync")
def sync(user_id=Depends(get_user_id)):
    sync_orders(user_id)
    # the dashboard calls this every minute, so a settle problem shouldn't stop the snapshot
    try:
        settle_finished_positions(user_id)
    except Exception as error:
        print("Settling positions failed:", type(error).__name__, error)
    return snapshot_portfolio(user_id)
