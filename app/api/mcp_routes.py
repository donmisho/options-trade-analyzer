"""
MCP Server — OTA-605 Entra OAuth 2.1 Resource Server + OTA-606/607/608 tools.

Mounts the `ota-market-data` MCP server at /mcp inside the existing FastAPI
process. Auth follows the OAuth 2.1 Resource Server pattern: Microsoft Entra
is the Authorization Server; OTA's /mcp is the Resource Server. The MCP Python
SDK's TokenVerifier validates each access token (JWKS signature, audience,
scope, expiry). User identity is resolved from the JWT's oid claim to a User
row in the users table (User.id == Entra OID).

The BFF cookie/CSRF path does NOT apply to /mcp — claude.ai is not a browser.

Observability: mcp_tool_observability() opens an OTel span and writes an
agent_run_log row per request with the resolved user_id. Fire-and-forget —
failures never block the tool response.
"""

import contextvars
import logging
import math
import time
import uuid
from datetime import date, datetime, timezone
from typing import Optional

import jwt
from jwt import PyJWKClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp

from mcp.server.fastmcp import FastMCP
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.auth.middleware.auth_context import get_access_token

from app.core.config import settings
from app.services.symbol_cache import to_api_symbol_cached
from app.core.secrets import SecretsManager
from app.models.database import AgentRunLog, BrokerSyncRun, User
from app.models.session import async_session
from app.providers.factory import CONTEXT_SOURCE_REGISTRY

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Contextvar: resolved user_id for the current MCP request
# ---------------------------------------------------------------------------
# Set during token verification; read by tool handlers for observability.
_mcp_user_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_user_id", default=None
)


# ---------------------------------------------------------------------------
# Resource identity — the MCP server URL as claude.ai sees it
# ---------------------------------------------------------------------------
# This value is (1) the `resource` field of the RFC 9728 protected resource
# metadata, which claude.ai requires to equal the connector URL exactly,
# (2) the RFC 8707 `resource` claude.ai sends to Entra, and therefore (3) the
# Application ID URI that must be registered on the ota-mcp-server app
# registration and the `aud` of the v1.0 access tokens Entra issues for it.
# No trailing slash: claude.ai canonicalizes the URL without one.


def _get_resource_server_url() -> str:
    """Derive the MCP resource server URL from the environment."""
    if settings.app_env == "production":
        return "https://oa.tmtctech.ai/mcp"
    elif settings.app_env != "development" or settings.azure_keyvault_url:
        # Deployed dev/staging environment
        return "https://oa-dev.tmtctech.ai/mcp"
    return "https://127.0.0.1:8000/mcp"


MCP_RESOURCE_URL: str = _get_resource_server_url()


def _dedupe_non_empty(values: list[str]) -> list[str]:
    """Drop empty strings and duplicates, preserving order."""
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


# ---------------------------------------------------------------------------
# Entra JWT Token Verifier (implements MCP SDK TokenVerifier protocol)
# ---------------------------------------------------------------------------

class EntraTokenVerifier:
    """Validate Entra-issued JWTs for the MCP Resource Server.

    Implements the mcp.server.auth.provider.TokenVerifier protocol:
        async def verify_token(self, token: str) -> AccessToken | None

    Validates: JWKS signature (RS256), audience, issuer, expiry, required scope.
    Resolves: oid claim → User row (User.id == Entra OID). Returns None if the
    user is not provisioned — the SDK treats this as a 401.
    """

    def __init__(self):
        self._jwks_url = (
            f"https://login.microsoftonline.com/{settings.entra_tenant_id}"
            f"/discovery/v2.0/keys"
        )
        # Accept both v1.0 and v2.0 issuer formats. Which one Entra uses depends
        # on the accessTokenAcceptedVersion in the app registration manifest.
        # az CLI issues v1.0 tokens; claude.ai may issue either.
        tenant = settings.entra_tenant_id
        self._valid_issuers = [
            f"https://login.microsoftonline.com/{tenant}/v2.0",
            f"https://sts.windows.net/{tenant}/",
        ]
        # Accept every audience Entra can stamp on a token for this API:
        #   - the MCP server URL, which claude.ai sends as the RFC 8707 `resource`
        #     and which must be registered as an Application ID URI (v1.0 aud)
        #   - the legacy api://<client-id> Application ID URI (v1.0 aud)
        #   - the bare client id GUID (v2.0 aud, requestedAccessTokenVersion=2)
        self._audience = settings.entra_mcp_application_id_uri
        self._audiences = _dedupe_non_empty([
            MCP_RESOURCE_URL,
            settings.entra_mcp_application_id_uri,
            settings.entra_mcp_client_id,
        ])
        self._required_scope = settings.entra_mcp_required_scope
        self._jwks_client = PyJWKClient(self._jwks_url, cache_keys=True)

    async def verify_token(self, token: str) -> AccessToken | None:
        """Verify a bearer token and return access info if valid."""
        try:
            signing_key = self._jwks_client.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self._audiences,
                issuer=self._valid_issuers,
                options={"verify_exp": True},
            )
        except jwt.ExpiredSignatureError:
            logger.debug("MCP auth: token expired")
            return None
        except jwt.InvalidTokenError as e:
            logger.debug(f"MCP auth: token validation failed: {e}")
            return None
        except Exception as e:
            logger.warning(f"MCP auth: unexpected error during token validation: {e}")
            return None

        # Check required scope (Entra JWT uses short form e.g. "mcp.invoke")
        scopes_short = claims.get("scp", "").split()
        if self._required_scope not in scopes_short:
            logger.warning(
                f"MCP auth: token missing required scope '{self._required_scope}' "
                f"(has: {scopes_short})"
            )
            return None

        # Resolve oid → User
        oid = claims.get("oid")
        if not oid:
            logger.warning("MCP auth: token missing oid claim")
            return None

        try:
            async with async_session() as db:
                result = await db.execute(select(User).where(User.id == oid))
                user = result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"MCP auth: DB lookup failed for oid {oid}: {e}")
            return None

        if user is None:
            logger.warning(f"MCP auth: oid {oid} not provisioned in users table")
            return None

        # Store resolved user_id in contextvar for tool handlers
        _mcp_user_id_var.set(str(user.id))

        # Include the short ("mcp.invoke") and every fully qualified form
        # ("https://oa.tmtctech.ai/mcp/mcp.invoke", "api://<client-id>/mcp.invoke").
        # Entra JWT uses the short form; the SDK middleware checks against
        # AuthSettings.required_scopes, which uses the MCP-URL-qualified form.
        scopes_full = _dedupe_non_empty(
            scopes_short
            + [f"{MCP_RESOURCE_URL}/{s}" for s in scopes_short]
            + ([f"{self._audience}/{s}" for s in scopes_short] if self._audience else [])
        )

        return AccessToken(
            token=token,
            client_id=claims.get("appid", claims.get("azp", "")),
            scopes=scopes_full,
            expires_at=claims.get("exp"),
        )


# ---------------------------------------------------------------------------
# FastMCP server instance — Stories 2–4 import this to register @mcp.tool()
# ---------------------------------------------------------------------------

_token_verifier = EntraTokenVerifier()

mcp = FastMCP(
    "ota-market-data",
    token_verifier=_token_verifier,
    auth=AuthSettings(
        issuer_url=f"https://login.microsoftonline.com/{settings.entra_tenant_id}/v2.0",
        resource_server_url=MCP_RESOURCE_URL,
        # claude.ai requests the scope exactly as advertised in the protected
        # resource metadata, together with resource=<MCP URL>. Entra only issues
        # the token when the scope's prefix equals that resource, so the
        # qualified scope must be built from the MCP URL, not api://<client-id>.
        required_scopes=[f"{MCP_RESOURCE_URL}/{settings.entra_mcp_required_scope}"],
        # EntraTokenVerifier checks `aud` itself; the SDK's own resource check
        # would reject every token because AccessToken.resource is not set.
        validate_token_resource=False,
    ),
    streamable_http_path="/",
    stateless_http=True,
    host="0.0.0.0",  # Disables auto DNS-rebinding protection (prod is behind Cloudflare)
)


# ---------------------------------------------------------------------------
# Initialization — called from main.py lifespan
# ---------------------------------------------------------------------------

_secrets_manager: Optional[SecretsManager] = None
_provider_factory = None


def init_mcp_routes(secrets_manager: SecretsManager) -> None:
    """Called from main.py lifespan to inject the SecretsManager reference."""
    global _secrets_manager
    _secrets_manager = secrets_manager


_signal_monitor = None


def init_mcp_signal_monitor(monitor) -> None:
    """The entry signal monitor built in main.py's lifespan, or None when it is switched off."""
    global _signal_monitor
    _signal_monitor = monitor


def init_mcp_provider(provider_factory) -> None:
    """Called from main.py lifespan after ProviderRegistry is ready."""
    global _provider_factory
    _provider_factory = provider_factory


def get_mcp_app() -> ASGIApp:
    """Return the MCP Starlette app with Entra OAuth auth.

    The SDK's streamable_http_app() automatically wires:
    - BearerAuthBackend (validates JWT via EntraTokenVerifier)
    - AuthContextMiddleware (populates auth_context_var)
    - RequireAuthMiddleware (checks scopes, returns 401/403 with WWW-Authenticate)
    """
    return mcp.streamable_http_app()


async def start_mcp_session_manager():
    """Start the MCP session manager's task group. Call from main.py lifespan.

    Returns an async context manager exit callback to shut it down.
    """
    ctx = mcp.session_manager.run()
    await ctx.__aenter__()
    return ctx


# ---------------------------------------------------------------------------
# Observability wrapper (Pattern 3 — Two-Track Observability)
# ---------------------------------------------------------------------------


async def mcp_tool_observability(
    tool_name: str,
    ticker: str | None = None,
    user_id: str | None = None,
    latency_ms: int | None = None,
    success: bool = True,
    error_code: str | None = None,
    db: AsyncSession | None = None,
) -> str | None:
    """
    Open an OTel span and write an agent_run_log row for one MCP tool call.

    Called by Stories 2–4 from inside each @mcp.tool() function.
    Fire-and-forget: failures are logged but never raised.

    Returns the otel_trace_id (or None if tracing is not configured).
    """
    run_id = str(uuid.uuid4())
    otel_trace_id = None

    # --- OTel span (best-effort) ---
    try:
        from app.agents.telemetry import _tracer
        if _tracer is not None:
            from opentelemetry.trace import SpanKind
            with _tracer.start_as_current_span(
                f"mcp/{tool_name}",
                kind=SpanKind.INTERNAL,
            ) as span:
                span.set_attribute("ota.mcp.tool", tool_name)
                if ticker:
                    span.set_attribute("ota.trade.symbol", ticker)
                if latency_ms is not None:
                    span.set_attribute("ota.latency_ms", latency_ms)
                span.set_attribute("ota.mcp.success", success)
                if error_code:
                    span.set_attribute("ota.mcp.error_code", error_code)

                trace_id = span.get_span_context().trace_id
                otel_trace_id = format(trace_id, "032x") if trace_id else None
    except Exception as e:
        logger.debug(f"MCP observability: OTel span failed (non-blocking): {e}")

    # --- agent_run_log row (best-effort) ---
    if db is not None:
        try:
            row = AgentRunLog(
                run_id=run_id,
                agent_name=f"mcp.{tool_name}",
                stage="tool_call",
                symbol=ticker,
                user_id=user_id,
                latency_ms=latency_ms,
                verdict="success" if success else "error",
                verdict_summary=error_code,
                otel_trace_id=otel_trace_id,
            )
            db.add(row)
            await db.commit()
        except Exception as e:
            logger.debug(f"MCP observability: agent_run_log write failed (non-blocking): {e}")
            try:
                await db.rollback()
            except Exception:
                pass

    return otel_trace_id


# ---------------------------------------------------------------------------
# Helper — resolve market-data provider (ADR-4 pass-through)
# ---------------------------------------------------------------------------


def _get_provider():
    """Return the active market-data provider via ProviderRegistry."""
    if _provider_factory is None:
        raise RuntimeError("MCP: ProviderRegistry not initialized")
    return _provider_factory.get_market_data(settings.default_market_data_provider)


def _get_mcp_user_id() -> str | None:
    """Return the resolved user_id from the current MCP request context.

    Set by EntraTokenVerifier.verify_token() during auth. Returns None if
    called outside an authenticated MCP request (e.g., during startup).
    """
    return _mcp_user_id_var.get()


# ---------------------------------------------------------------------------
# MCP Tools — OTA-606
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_quote(ticker: str) -> dict:
    """Get a real-time price quote for a stock or ETF.

    Returns the last traded price, daily change, volume, 52-week range,
    and previous close for the given ticker symbol. Use this to check
    current prices before analyzing option chains.

    Args:
        ticker: Stock or ETF symbol (e.g. "QQQ", "AAPL", "SPY").

    Returns:
        A dict with ticker, price, volume, prev_close, change (net change
        from the prior close), change_pct, day_high, day_low and timestamp.
        day_high and day_low are null when the quote carries none. Returns
        an error object with error_code if the ticker is not found or the
        upstream provider is unavailable.
    """
    t0 = time.monotonic()
    user_id = _get_mcp_user_id()

    try:
        provider = _get_provider()
        api_ticker = to_api_symbol_cached(ticker, "schwab")
        result = await provider.get_quote(api_ticker)

        latency_ms = int((time.monotonic() - t0) * 1000)

        # Translate adapter shape → MCP spec shape
        response = {
            "ticker": result["symbol"],
            "price": result["price"],
            "bid": None,  # Not in Schwab quote adapter
            "ask": None,
            "volume": result["volume"],
            "prev_close": result.get("previous_close"),
            "change": result.get("change"),
            "change_pct": result.get("change_pct"),
            # OTA-858: range used and room need the day's range. The adapter
            # defaults a missing high or low to 0; pass null instead of a fake 0.
            "day_high": result.get("day_high") or None,
            "day_low": result.get("day_low") or None,
            "timestamp": result["timestamp"].isoformat() if hasattr(result.get("timestamp", ""), "isoformat") else str(result.get("timestamp", "")),
            "market_state": None,  # Not in adapter; omitted per Phase 1 decision
        }

        # Fire-and-forget observability
        async with async_session() as db:
            await mcp_tool_observability(
                "get_quote", ticker=ticker, user_id=user_id,
                latency_ms=latency_ms, success=True, db=db,
            )

        return response

    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        err_str = str(e).lower()

        if "not found" in err_str or "no data" in err_str or "symbol" in err_str:
            error_code = "TICKER_NOT_FOUND"
        else:
            error_code = "SCHWAB_UNAVAILABLE"

        # Fire-and-forget observability
        try:
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_quote", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code=error_code, db=db,
                )
        except Exception:
            pass

        return {"error": True, "error_code": error_code, "message": str(e)}


@mcp.tool()
async def get_option_chain(
    ticker: str,
    expiration: str,
    option_type: str = "both",
    strike_range_pct: float = 0.15,
) -> dict:
    """Get the option chain for a ticker filtered to a specific expiration date.

    Returns all option contracts (calls, puts, or both) for the given ticker
    and expiration, filtered to strikes within a percentage range of the
    underlying price. Each contract includes bid, ask, mid, last, volume,
    open interest, implied volatility (as decimal), and full greeks.

    Args:
        ticker: Stock or ETF symbol (e.g. "QQQ", "AAPL").
        expiration: Expiration date in YYYY-MM-DD format (e.g. "2026-06-20").
        option_type: "call", "put", or "both" (default "both").
        strike_range_pct: Fraction of underlying price to filter strikes.
            0.15 means ±15% of current price. Default 0.15.

    Returns:
        A dict with ticker, underlying_price, expiration, dte, and an options
        array. Each option has occ_symbol, strike, type, bid, ask, mid, last,
        volume, open_interest, iv, delta, gamma, theta, vega. Returns an error
        object with error_code on failure.
    """
    t0 = time.monotonic()
    user_id = _get_mcp_user_id()

    try:
        # Compute DTE from expiration string
        try:
            exp_date = datetime.strptime(expiration, "%Y-%m-%d").date()
        except ValueError:
            return {
                "error": True,
                "error_code": "EXPIRATION_INVALID",
                "message": f"Invalid date format: {expiration}. Use YYYY-MM-DD.",
            }

        today = datetime.now(timezone.utc).date()
        dte = (exp_date - today).days

        if dte < 0:
            return {
                "error": True,
                "error_code": "EXPIRATION_INVALID",
                "message": f"Expiration {expiration} is in the past.",
            }

        # Convert MCP strike_range_pct (decimal fraction) to adapter scale (percentage)
        adapter_strike_pct = strike_range_pct * 100  # 0.15 → 15.0

        # Map option_type for the adapter
        adapter_option_type = None  # "both" → None (adapter returns all)
        if option_type in ("call", "put"):
            adapter_option_type = option_type

        provider = _get_provider()
        api_ticker = to_api_symbol_cached(ticker, "schwab")
        chain = await provider.get_chain(
            symbol=api_ticker,
            min_dte=dte,
            max_dte=dte,
            strike_range_pct=adapter_strike_pct,
            option_type=adapter_option_type,
        )

        underlying_price = chain["underlying_price"]

        # Filter contracts to the exact expiration date
        # (adapter may return nearby dates if DTE math is off by a day)
        filtered = []
        for c in chain.get("contracts", []):
            if c.get("expiration") != expiration:
                continue
            filtered.append({
                "occ_symbol": c["symbol"],
                "strike": c["strike"],
                "type": c["option_type"],
                "bid": c["bid"],
                "ask": c["ask"],
                "mid": c["mid"],
                "last": c.get("last"),
                "volume": c["volume"],
                "open_interest": c["open_interest"],
                "iv": c.get("implied_volatility"),
                "delta": c.get("delta"),
                "gamma": c.get("gamma"),
                "theta": c.get("theta"),
                "vega": c.get("vega"),
            })

        latency_ms = int((time.monotonic() - t0) * 1000)

        # Check if we got any contracts — if not, expiration may be invalid
        if not filtered and expiration not in chain.get("expirations_available", []):
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_option_chain", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code="EXPIRATION_INVALID", db=db,
                )
            return {
                "error": True,
                "error_code": "EXPIRATION_INVALID",
                "message": f"Expiration {expiration} is not available for {ticker}.",
                "available_expirations": chain.get("expirations_available", [])[:10],
            }

        response = {
            "ticker": chain["underlying"],
            "underlying_price": underlying_price,
            "expiration": expiration,
            "dte": dte,
            "options": filtered,
        }

        # Fire-and-forget observability
        async with async_session() as db:
            await mcp_tool_observability(
                "get_option_chain", ticker=ticker, user_id=user_id,
                latency_ms=latency_ms, success=True, db=db,
            )

        return response

    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        err_str = str(e).lower()

        if "not found" in err_str or "no data" in err_str or "symbol" in err_str:
            error_code = "TICKER_NOT_FOUND"
        else:
            error_code = "SCHWAB_UNAVAILABLE"

        try:
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_option_chain", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code=error_code, db=db,
                )
        except Exception:
            pass

        return {"error": True, "error_code": error_code, "message": str(e)}


# ---------------------------------------------------------------------------
# MCP Tools — OTA-607
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_smas(ticker: str, periods: list[int] | None = None) -> dict:
    """Get simple moving averages and trend alignment for a stock or ETF.

    Returns SMA values for the requested periods, the percentage distance
    between current price and each SMA, and an overall alignment signal
    (bullish, bearish, mixed, or neutral). Use this to check trend
    alignment before evaluating option trades — for example, the
    "extended >5% below 50-day SMA" flag uses the price_vs_sma_pct field.

    Args:
        ticker: Stock or ETF symbol (e.g. "QQQ", "AAPL", "SPY").
        periods: List of SMA periods in trading days (e.g. [8, 21, 50]).
            Defaults to [8, 21, 50] if not provided.

    Returns:
        A dict with ticker, current_price, smas (keyed by period with
        value and price_vs_sma_pct), alignment, and as_of date. Returns
        an error object with error_code if the ticker is not found, the
        provider is unavailable, or insufficient price history exists
        for a requested period.
    """
    t0 = time.monotonic()
    user_id = _get_mcp_user_id()

    if periods is None:
        periods = [8, 21, 50]

    try:
        provider = _get_provider()

        # Determine how many months of daily history to request.
        # ~20 trading days per month; request enough to cover the longest period.
        max_period = max(periods)
        needed_months = math.ceil(max_period / 20) + 1  # +1 for safety margin
        # Schwab month periodType accepts: 1, 2, 3, 6
        valid_months = [1, 2, 3, 6]
        request_months = next((m for m in valid_months if m >= needed_months), None)

        if request_months is None:
            # Periods requiring > 6 months (~120 trading days) exceed
            # what the provider returns as daily candles.
            latency_ms = int((time.monotonic() - t0) * 1000)
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_smas", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code="INSUFFICIENT_HISTORY", db=db,
                )
            return {
                "error": True,
                "error_code": "INSUFFICIENT_HISTORY",
                "message": (
                    f"Period {max_period} exceeds available daily price history. "
                    f"Maximum supported period is approximately 120 trading days."
                ),
            }

        # Fetch price history and current quote
        api_ticker = to_api_symbol_cached(ticker, "schwab")
        candles = await provider.get_price_history(api_ticker, num_periods=request_months)
        quote = await provider.get_quote(api_ticker)

        current_price = quote.get("price", 0)
        if not current_price or current_price <= 0:
            latency_ms = int((time.monotonic() - t0) * 1000)
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_smas", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code="TICKER_NOT_FOUND", db=db,
                )
            return {
                "error": True,
                "error_code": "TICKER_NOT_FOUND",
                "message": f"Could not resolve current price for {ticker}.",
            }

        closes = [c["close"] for c in candles if isinstance(c.get("close"), (int, float))]

        # Compute each requested SMA
        smas = {}
        insufficient = []
        for period in periods:
            if len(closes) < period:
                insufficient.append(period)
                continue
            sma_value = round(sum(closes[-period:]) / period, 2)
            pct = round(((current_price - sma_value) / sma_value) * 100, 2)
            smas[str(period)] = {
                "value": sma_value,
                "price_vs_sma_pct": pct,
            }

        if insufficient:
            latency_ms = int((time.monotonic() - t0) * 1000)
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_smas", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code="INSUFFICIENT_HISTORY", db=db,
                )
            return {
                "error": True,
                "error_code": "INSUFFICIENT_HISTORY",
                "message": (
                    f"Only {len(closes)} trading days of history available. "
                    f"Insufficient for period(s): {insufficient}."
                ),
            }

        # Compute alignment
        above = [current_price > smas[str(p)]["value"] for p in periods]
        if all(above):
            alignment = "bullish"
        elif not any(above):
            alignment = "bearish"
        else:
            alignment = "mixed"

        latency_ms = int((time.monotonic() - t0) * 1000)

        response = {
            "ticker": ticker.upper(),
            "current_price": current_price,
            "smas": smas,
            "alignment": alignment,
            "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }

        # Fire-and-forget observability
        async with async_session() as db:
            await mcp_tool_observability(
                "get_smas", ticker=ticker, user_id=user_id,
                latency_ms=latency_ms, success=True, db=db,
            )

        return response

    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        err_str = str(e).lower()

        if "not found" in err_str or "no data" in err_str or "symbol" in err_str:
            error_code = "TICKER_NOT_FOUND"
        else:
            error_code = "SCHWAB_UNAVAILABLE"

        try:
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_smas", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code=error_code, db=db,
                )
        except Exception:
            pass

        return {"error": True, "error_code": error_code, "message": str(e)}


# ---------------------------------------------------------------------------
# MCP Tools — OTA-608
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_earnings_date(ticker: str) -> dict:
    """Get the next confirmed earnings date for a stock, or confirm ETF status.

    For equities and ADRs, returns the next scheduled earnings date from
    Finnhub's confirmed-events feed, the time of day (before open / after
    close), and the number of calendar days until the event. Use this to
    check the no-earnings-holds rule before recommending option trades.

    For ETFs and other non-equity security types, returns immediately with
    next_earnings: null and is_etf: true — ETFs don't report earnings and
    automatically satisfy the no-earnings-holds rule.

    Args:
        ticker: Stock or ETF symbol (e.g. "MSFT", "QQQ", "SPY").

    Returns:
        For equities: ticker, next_earnings (date, time, confirmed, source),
        and days_until. For ETFs: ticker, next_earnings null, is_etf true.
        Returns an error object if the ticker is not in the symbol reference
        database or if Finnhub has no earnings record for the ticker.
    """
    t0 = time.monotonic()
    user_id = _get_mcp_user_id()

    try:
        # Step 1: Look up security type from symbol_reference (no ORM model)
        async with async_session() as db:
            result = await db.execute(
                text("SELECT asset_type FROM symbol_reference WHERE symbol = :sym"),
                {"sym": ticker.upper()},
            )
            row = result.fetchone()

        if row is None:
            latency_ms = int((time.monotonic() - t0) * 1000)
            try:
                async with async_session() as db:
                    await mcp_tool_observability(
                        "get_earnings_date", ticker=ticker, user_id=user_id,
                        latency_ms=latency_ms, success=False,
                        error_code="TICKER_NOT_FOUND", db=db,
                    )
            except Exception:
                pass
            return {
                "error": True,
                "error_code": "TICKER_NOT_FOUND",
                "message": f"Ticker {ticker.upper()} not found in symbol reference.",
            }

        asset_type = row[0]

        # Step 2: Non-equity, non-ADR → ETF short-circuit (no Finnhub call)
        if asset_type not in ("Equity", "ADR"):
            latency_ms = int((time.monotonic() - t0) * 1000)
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_earnings_date", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=True, db=db,
                )
            return {
                "ticker": ticker.upper(),
                "next_earnings": None,
                "is_etf": True,
            }

        # Step 3: Equity/ADR → call FinnhubEarnings adapter
        source = CONTEXT_SOURCE_REGISTRY.get("finnhub_earnings")
        if source is None:
            latency_ms = int((time.monotonic() - t0) * 1000)
            try:
                async with async_session() as db:
                    await mcp_tool_observability(
                        "get_earnings_date", ticker=ticker, user_id=user_id,
                        latency_ms=latency_ms, success=False,
                        error_code="EARNINGS_DATA_UNAVAILABLE", db=db,
                    )
            except Exception:
                pass
            return {
                "error": True,
                "error_code": "EARNINGS_DATA_UNAVAILABLE",
                "message": "Finnhub earnings provider not registered.",
            }

        raw = await source.fetch(ticker.upper())
        normalized = source.normalize(raw)

        earnings_date_str = normalized.get("next_earnings_date")

        if not earnings_date_str:
            latency_ms = int((time.monotonic() - t0) * 1000)
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_earnings_date", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code="EARNINGS_DATA_UNAVAILABLE", db=db,
                )
            return {
                "error": True,
                "error_code": "EARNINGS_DATA_UNAVAILABLE",
                "message": f"No upcoming earnings date found for {ticker.upper()}.",
            }

        # Compute days_until
        earnings_date = date.fromisoformat(earnings_date_str)
        today = date.today()
        days_until = (earnings_date - today).days

        # Map Finnhub time_of_day codes to spec labels
        time_map = {"bmo": "before_open", "amc": "after_close", "dmh": "during_market_hours"}
        time_label = time_map.get(normalized.get("time_of_day"), normalized.get("time_of_day"))

        latency_ms = int((time.monotonic() - t0) * 1000)

        response = {
            "ticker": ticker.upper(),
            "next_earnings": {
                "date": earnings_date_str,
                "time": time_label,
                "confirmed": True,
                "source": "finnhub",
            },
            "days_until": days_until,
        }

        async with async_session() as db:
            await mcp_tool_observability(
                "get_earnings_date", ticker=ticker, user_id=user_id,
                latency_ms=latency_ms, success=True, db=db,
            )

        return response

    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)

        try:
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_earnings_date", ticker=ticker, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code="EARNINGS_DATA_UNAVAILABLE", db=db,
                )
        except Exception:
            pass

        return {
            "error": True,
            "error_code": "EARNINGS_DATA_UNAVAILABLE",
            "message": str(e),
        }


# ---------------------------------------------------------------------------
# MCP Tool — OTA-855 trade fills (the dashboard's live data source)
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_trade_fills(
    start_date: str | None = None,
    end_date: str | None = None,
    account: str | None = None,
    limit: int = 5000,
) -> dict:
    """Get the account's option fills with each fill's market context.

    Rows come from the broker activity tables the account activity poller fills
    every 15 minutes in market hours from the Schwab Trader API, in the shape of
    the thinkorswim statement's Trades sheet (trade_datetime, symbol, strike,
    contract_count, contract_price, net_profit_loss, account, type, structure and
    the rest) plus the context captured at the poll after the fill: atr_used
    (|underlying net change| / daily ATR14), atr14, underlying_net_change,
    option_bid, option_ask, spread, spread_pct_mid, context_kind
    ("live" from quotes at the poll; "minute" for a context captured more than
    30 minutes after the fill, read from the underlying's one-minute bar at the
    fill, with no option quote; "daily" from the day's candle for older fills or
    when no bar is found), context_captured_at (UTC, where trade_datetime is in
    display_tz) and context_lag_seconds.

    Args:
        start_date: First trade date to include, YYYY-MM-DD. Omit for all stored fills.
        end_date: Last trade date to include, YYYY-MM-DD.
        account: Account label to keep, e.g. "Options" or "IRA". Omit for every account.
        limit: Most rows to return (default 5000, at most 20000).

    Returns:
        {"columns": [...], "rows": [{...}], "count": n, "as_of": iso-time,
        "display_tz": zone of trade_datetime, "source": "broker_transactions"},
        oldest fill first. Returns an error object with error_code if the caller
        is not provisioned or the dates are malformed.
    """
    from app.services.trade_fills import list_fill_rows, parse_day

    t0 = time.monotonic()
    user_id = _get_mcp_user_id()
    if not user_id:
        return {"error": True, "error_code": "UNAUTHENTICATED", "message": "No provisioned user for this token."}
    try:
        async with async_session() as db:
            result = await list_fill_rows(db, user_id, parse_day(start_date), parse_day(end_date), account, limit)
            latency_ms = int((time.monotonic() - t0) * 1000)
            await mcp_tool_observability("get_trade_fills", ticker=None, user_id=user_id,
                                         latency_ms=latency_ms, success=True, db=db)
        return result
    except ValueError as e:
        return {"error": True, "error_code": "BAD_DATE", "message": str(e)}
    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        try:
            async with async_session() as db:
                await mcp_tool_observability("get_trade_fills", ticker=None, user_id=user_id,
                                             latency_ms=latency_ms, success=False, error_code="DB_UNAVAILABLE", db=db)
        except Exception:
            pass
        return {"error": True, "error_code": "DB_UNAVAILABLE", "message": str(e)}


# ---------------------------------------------------------------------------
# MCP Tool — working orders (the stop resting behind each open position)
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_working_orders(
    symbols: str | None = None,
    account: str | None = None,
    role: str | None = None,
    limit: int = 500,
) -> dict:
    """Get the orders still resting at the broker: stops, targets and unfilled entries.

    Read-only. Rows come from the broker activity tables the account activity
    poller refreshes every 15 minutes in market hours from the Schwab Trader API,
    so an order placed, moved or cancelled since the last poll is not reflected:
    synced_at and sync_age_seconds say how old the picture is. Nothing here places,
    changes or cancels an order.

    Each row is one order, or one child of an OCO or trigger bracket, whose status
    is not finished (WORKING, AWAITING_PARENT_ORDER, AWAITING_STOP_CONDITION,
    PENDING_ACTIVATION, QUEUED and the like). role is "stop" (a closing STOP,
    STOP_LIMIT or TRAILING_STOP), "target" (a closing LIMIT), "entry" (an opening
    order) or "other". stop_price is the trigger of a stop; price is the limit of a
    target, an entry or a stop-limit. A trailing stop carries stop_price_offset and
    its link basis and type instead of a fixed stop_price. strike is "580" or, for
    a vertical, "580/585"; option_symbol is the primary leg.

    Args:
        symbols: Comma list of underlyings to keep, e.g. "IWM,SPY". Omit for all.
        account: Account label to keep, e.g. "Options" or "IRA". Omit for every account.
        role: Comma list of roles to keep, e.g. "stop" or "stop,target". Omit for all.
        limit: Most rows to return (default 500, at most 2000).

    Returns:
        {"columns": [...], "rows": [{...}], "count": n, "truncated",
        "unconfirmed_older_orders" (orders entered before the poller's 7-day order
        window, left out because their status is no longer re-read), "synced_at"
        (end of the poller's last good run, display zone), "sync_age_seconds",
        "as_of", "display_tz", "source": "broker_orders"}, newest order first.
        Returns an error object with error_code if the caller is not provisioned
        or the table cannot be read.
    """
    from app.services.working_orders import list_working_order_rows

    t0 = time.monotonic()
    user_id = _get_mcp_user_id()
    if not user_id:
        return {"error": True, "error_code": "UNAUTHENTICATED", "message": "No provisioned user for this token."}
    keep_symbols = [s.strip().upper() for s in (symbols or "").split(",") if s.strip()] or None
    keep_roles = [r.strip().lower() for r in (role or "").split(",") if r.strip()] or None
    try:
        async with async_session() as db:
            result = await list_working_order_rows(db, user_id, keep_symbols, account, keep_roles, limit)
            latency_ms = int((time.monotonic() - t0) * 1000)
            await mcp_tool_observability("get_working_orders", ticker=None, user_id=user_id,
                                         latency_ms=latency_ms, success=True, db=db)
        return result
    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        try:
            async with async_session() as db:
                await mcp_tool_observability("get_working_orders", ticker=None, user_id=user_id,
                                             latency_ms=latency_ms, success=False, error_code="DB_UNAVAILABLE", db=db)
        except Exception:
            pass
        return {"error": True, "error_code": "DB_UNAVAILABLE", "message": str(e)}


# ---------------------------------------------------------------------------
# MCP Tool — underlying price bars (Schwab /pricehistory through get_bars)
# ---------------------------------------------------------------------------

# Most calendar days one call may span: one Schwab request each.
_PRICE_HISTORY_MAX_DAYS = {"1m": 10, "5m": 90, "15m": 90, "1d": 730}
_PRICE_HISTORY_SOURCE = {"1m": "1m", "5m": "5m", "15m": "5m", "1d": "1d"}
_PRICE_HISTORY_COLUMNS = ["bar_start", "bar_start_utc", "session_date", "session",
                          "open", "high", "low", "close", "volume", "complete"]


@mcp.tool()
async def get_price_history(
    ticker: str,
    frequency: str = "1m",
    start_date: str | None = None,
    end_date: str | None = None,
    extended: bool = False,
    include_forming: bool = False,
    limit: int = 2000,
) -> dict:
    """Get intraday or daily price bars for a stock or ETF.

    Bars come straight from Schwab's price history (nothing is stored), oldest
    first. Use 1m or 5m bars to read intraday momentum, VWAP and volume; use 1d
    bars for ATR and trend.

    Args:
        ticker: Stock or ETF symbol (e.g. "IWM", "NVDA").
        frequency: "1m", "5m", "15m" or "1d" (default "1m"). 15m bars are built
            from 5m bars, aligned to the 09:30 New York open.
        start_date: First New York date, YYYY-MM-DD. Omit for the latest session
            with bars (1m, 5m, 15m) or the last 60 days (1d).
        end_date: Last New York date, YYYY-MM-DD. Omit for today.
        extended: Include pre- and post-market bars (intraday only). Default false.
        include_forming: Include the bar still forming, marked complete=false.
            Default false, so every bar returned is final.
        limit: Most bars to return (default 2000, at most 5000). The newest are kept.

    Returns:
        {"ticker", "frequency", "columns": [...], "rows": [{bar_start (display
        zone), bar_start_utc, session_date, session ("pre", "reg" or "post"),
        open, high, low, close, volume, complete}], "count", "truncated",
        "first_bar", "last_bar", "as_of", "display_tz", "source"}. A span over
        10 days of 1m bars, 90 days of 5m or 15m bars or 730 days of 1d bars
        returns error_code BAD_RANGE. Returns an error object with error_code
        on any failure; an empty rows list means Schwab had no bars.
    """
    from datetime import timedelta

    from app.services.broker_activity import zone
    from app.services.price_bars import (
        aggregate, bar_session, bar_windows, complete, early_close_dates, iso_utc, ny_date, to_utc,
    )
    from app.services.trade_fills import parse_day

    t0 = time.monotonic()
    user_id = _get_mcp_user_id()

    async def observe(success: bool, error_code: str | None = None):
        try:
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_price_history", ticker=ticker, user_id=user_id,
                    latency_ms=int((time.monotonic() - t0) * 1000), success=success,
                    error_code=error_code, db=db,
                )
        except Exception:
            pass

    def fail(error_code: str, message: str) -> dict:
        return {"error": True, "error_code": error_code, "message": message}

    if frequency not in _PRICE_HISTORY_MAX_DAYS:
        return fail("BAD_FREQUENCY", f"frequency must be one of {list(_PRICE_HISTORY_MAX_DAYS)}")
    try:
        first, last = parse_day(start_date), parse_day(end_date)
    except ValueError as e:
        return fail("BAD_DATE", str(e))

    now = datetime.now(timezone.utc)
    today = ny_date(now)
    last = last or today
    latest_session_only = first is None and frequency != "1d"
    if first is None:
        # No start: look back far enough to cross a long weekend, then keep the newest session.
        first = last - timedelta(days=60 if frequency == "1d" else 5)
    if first > last:
        return fail("BAD_RANGE", "start_date must be on or before end_date")
    max_days = _PRICE_HISTORY_MAX_DAYS[frequency]
    if (last - first).days + 1 > max_days:
        return fail("BAD_RANGE", f"{frequency} bars span at most {max_days} days per call")
    limit = max(1, min(int(limit or 2000), 5000))

    try:
        provider = _get_provider()
        if not hasattr(provider, "get_bars"):
            return fail("NOT_SUPPORTED", "Price bars are not supported by this provider")
        api_ticker = to_api_symbol_cached(ticker, "schwab")
        source = _PRICE_HISTORY_SOURCE[frequency]
        early = early_close_dates(settings.price_bars_early_closes)

        bars: list[dict] = []
        for w_start, w_end in bar_windows(source, first, last):
            bars.extend(await provider.get_bars(api_ticker, source, w_start, w_end, extended))
        if frequency == "15m":
            bars = aggregate(bars, minutes=15)

        display = zone(settings.broker_activity_display_tz)
        rows, seen = [], set()
        for b in sorted(bars, key=lambda x: int(x["datetime"])):
            stamp = int(b["datetime"])
            if stamp in seen:
                continue
            seen.add(stamp)
            bar_start = to_utc(stamp)
            if frequency == "1d":
                session_date, session = ny_date(bar_start), "reg"
                done = complete(bar_start, "1d", now, early)
            else:
                session_date, session = bar_session(bar_start, early)
                done = bar_start + timedelta(minutes=int(frequency[:-1])) <= now
            if session_date < first or session_date > last:
                continue
            if not done and not include_forming:
                continue
            rows.append({
                "bar_start": bar_start.astimezone(display).isoformat(timespec="seconds"),
                "bar_start_utc": iso_utc(bar_start),
                "session_date": session_date.isoformat(),
                "session": session,
                "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
                "volume": int(b.get("volume") or 0),
                "complete": done,
            })
        if latest_session_only and rows:
            newest = rows[-1]["session_date"]
            rows = [r for r in rows if r["session_date"] == newest]
        truncated = len(rows) > limit
        if truncated:
            rows = rows[-limit:]

        await observe(True)
        return {
            "ticker": ticker.upper(),
            "frequency": frequency,
            "columns": _PRICE_HISTORY_COLUMNS,
            "rows": rows,
            "count": len(rows),
            "truncated": truncated,
            "first_bar": rows[0]["bar_start"] if rows else None,
            "last_bar": rows[-1]["bar_start"] if rows else None,
            "as_of": now.astimezone(display).isoformat(timespec="seconds"),
            "display_tz": settings.broker_activity_display_tz,
            "source": "schwab_pricehistory",
        }
    except Exception as e:
        err_str = str(e).lower()
        if any(m in err_str for m in ("re-authenticate", "reconnect your schwab", "no schwab tokens", "refresh token expired", "401")):
            error_code = "SCHWAB_AUTH"
        elif "not found" in err_str or "no data" in err_str:
            error_code = "TICKER_NOT_FOUND"
        else:
            error_code = "SCHWAB_UNAVAILABLE"
        await observe(False, error_code)
        return fail(error_code, str(e))


# ---------------------------------------------------------------------------
# MCP Tool — entry signals (the signal monitor's current-state table)
# ---------------------------------------------------------------------------

SIGNAL_COLUMNS = [
    "symbol", "status", "direction", "message", "evaluated_at", "age_seconds", "status_since",
    "price", "vwap", "trend_15m", "push_bar_at", "push", "push_pct_atr", "push_strong", "volume_ratio",
    "atr", "prev_close", "net_change", "atr_used_pct", "range_used_pct",
    "day_dir", "call_room_pct", "put_room_pct",
    "gate_day", "gate_trend", "gate_push", "gate_volume", "gate_room", "gate_contract",
    "option_symbol", "put_call", "expiration", "dte", "strike", "delta",
    "option_bid", "option_ask", "option_mid", "spread_pct",
]
_SIGNAL_TIME_COLUMNS = ("evaluated_at", "status_since", "push_bar_at")
_SIGNAL_STATUS_ORDER = {"signal": 0, "no_contract": 1, "watch": 2, "idle": 3, "no_data": 4, "error": 5}
# Rows older than this were not rewritten by the last two runs of the one-minute loop.
SIGNAL_FRESH_SECONDS = 150


@mcp.tool()
async def get_signals(symbols: str | None = None, status: str | None = None) -> dict:
    """Get the current entry signals for short-dated long options.

    One row per watched underlying, rewritten every minute in the regular session
    by the server's signal monitor (plain arithmetic on Schwab 1-minute bars, no
    AI). This is the current state only, not a history. Each row carries the
    measures, one pass/fail flag per entry condition, and the contract picked
    once every condition on the underlying passes.

    status per row: "signal" (every gate passes and a contract fits),
    "no_contract" (the underlying passes, no contract fits; see message), "watch"
    (the day's move, the trend and the room pass, waiting for the 5-minute push),
    "idle" (message says why when the day is flat, the room is spent or the entry
    is against the day), "no_data" or "error" (see message). direction is "call"
    or "put". day_dir is "up" or "down", null on a flat day.

    The day is the regular session. atr_used_pct is the size of the day's move,
    |price - prior close| over the daily ATR; net_change carries its sign.
    range_used_pct is the day's high minus its low over the daily ATR, with both
    stretched to the prior close. call_room_pct is 100 minus the travel up from
    the day's low and put_room_pct is 100 minus the travel down from the day's
    high, each as a percent of the daily ATR; either can go negative.

    Gates: gate_day (atr_used_pct reached rules.day_move_min_pct, held until it
    falls under rules.day_move_hold_pct, and the entry is on the day's side: a
    call on an up day, a put on a down day), gate_trend (price on the right side
    of the session VWAP and the 15-minute trend agrees), gate_push (the 5-minute
    bar at push_bar_at moved at least rules.push_min_pct_atr of the daily ATR),
    gate_volume (that bar's volume against the average of the 5-minute bars
    before it), gate_room (travel on the day's side, 100 minus that side's room,
    is under rules.room_used_max_pct; rules.room_thin_used_pct is where a display
    turns amber), gate_contract (DTE, delta and spread_pct inside the rules). A
    null gate could not be judged yet.

    Args:
        symbols: Comma list of underlyings to keep, e.g. "IWM,NVDA". Omit for all.
        status: Comma list of statuses to keep, e.g. "signal,watch". Omit for all.

    Returns:
        {"columns": [...], "rows": [{...}], "count", "as_of", "fresh" (true when
        the newest row is under 150 seconds old; when false the rows are the last
        ones written, e.g. at the close, and age_seconds says how old),
        "rules": the thresholds in force, "monitor": {enabled, last_run {status,
        message, symbols, signals, errors, started_at}}, "display_tz", "source"}.
        Times are in the display zone. Returns an error object with error_code if
        the caller is not provisioned or the table cannot be read.
    """
    from app.models.database import EntrySignal
    from app.services.broker_activity import zone
    from app.services.entry_signals import EntryRules

    t0 = time.monotonic()
    user_id = _get_mcp_user_id()
    if not user_id:
        return {"error": True, "error_code": "UNAUTHENTICATED", "message": "No provisioned user for this token."}

    display = zone(settings.broker_activity_display_tz)

    def local_iso(moment: Optional[datetime]) -> Optional[str]:
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(display).isoformat(timespec="seconds")

    keep_symbols = {s.strip().upper() for s in (symbols or "").split(",") if s.strip()}
    keep_status = {s.strip().lower() for s in (status or "").split(",") if s.strip()}
    now = datetime.now(timezone.utc)
    try:
        async with async_session() as db:
            found = (await db.execute(select(EntrySignal).where(EntrySignal.user_id == user_id))).scalars().all()
            rows, newest = [], None
            for r in found:
                evaluated = r.evaluated_at.replace(tzinfo=timezone.utc) if r.evaluated_at else None
                if evaluated and (newest is None or evaluated > newest):
                    newest = evaluated
                if (keep_symbols and r.symbol not in keep_symbols) or (keep_status and r.status not in keep_status):
                    continue
                row = {c: getattr(r, c, None) for c in SIGNAL_COLUMNS if c != "age_seconds"}
                row["age_seconds"] = int((now - evaluated).total_seconds()) if evaluated else None
                for c in _SIGNAL_TIME_COLUMNS:
                    row[c] = local_iso(row[c])
                rows.append({c: row[c] for c in SIGNAL_COLUMNS})
            rows.sort(key=lambda x: (_SIGNAL_STATUS_ORDER.get(x["status"], 9), -(x["push_pct_atr"] or 0), x["symbol"]))
            await mcp_tool_observability("get_signals", ticker=None, user_id=user_id,
                                         latency_ms=int((time.monotonic() - t0) * 1000), success=True, db=db)

        monitor = _signal_monitor
        last = monitor.last_run if monitor is not None else None
        return {
            "columns": SIGNAL_COLUMNS,
            "rows": rows,
            "count": len(rows),
            "as_of": local_iso(newest),
            "fresh": newest is not None and (now - newest).total_seconds() < SIGNAL_FRESH_SECONDS,
            "rules": (monitor.rules if monitor is not None else EntryRules()).as_dict(),
            "monitor": {
                "enabled": monitor is not None,
                "interval_seconds": 60,
                "last_run": None if last is None else {
                    "status": last.status, "message": last.message, "symbols": last.symbols,
                    "signals": last.signals, "errors": last.errors, "started_at": local_iso(last.started_at),
                },
            },
            "display_tz": settings.broker_activity_display_tz,
            "source": "entry_signals",
        }
    except Exception as e:
        try:
            async with async_session() as db:
                await mcp_tool_observability("get_signals", ticker=None, user_id=user_id,
                                             latency_ms=int((time.monotonic() - t0) * 1000), success=False,
                                             error_code="DB_UNAVAILABLE", db=db)
        except Exception:
            pass
        return {"error": True, "error_code": "DB_UNAVAILABLE", "message": str(e)}


# ---------------------------------------------------------------------------
# MCP Tool — trade candidates (the INTRADAY strategies of the Insight Engine)
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_trade_candidates(symbols: str | None = None, strategy: str | None = None,
                               dte_min: int | None = None, dte_max: int | None = None) -> dict:
    """Get the call (GO, WEAK, WAIT or NO) on one short-dated option per underlying.

    One row per underlying: the contract on the side of the day's net change,
    strike nearest the money at the nearest expiry inside the DTE range, and the
    Insight Engine's call on it from four checks: day (the day's move has a
    side), trend (with the day), window (time of day) and cost (spread). Each
    check carries a state: g passes, w short of it, r blocks, u no reading.
    Rules, thresholds and weights are engine configuration. Day and trend come
    from the signal monitor, so a name it does not watch reads WAIT. Account
    locks are not applied.

    Args:
        symbols: Comma list of underlyings. Omit for the monitor's list.
        strategy: Which INTRADAY strategy to apply. Omit for the default.
        dte_min, dte_max: Days-to-expiry range. Omit for the strategy's own.

    Returns:
        {"columns": [...], "rows": [{...}], "count", "strategy", "strategies",
        "dte_min", "dte_max", "config_version", "as_of", "truncated",
        "auth_error"}, or an error object with error_code.
    """
    from app.ota_adapters.engine_runtime import get_engine_runtime
    from app.services import trade_candidates

    t0 = time.monotonic()
    user_id = _get_mcp_user_id()
    if not user_id:
        return {"error": True, "error_code": "UNAUTHENTICATED", "message": "No provisioned user for this token."}

    async def observe(success: bool, error_code: Optional[str] = None) -> None:
        try:
            async with async_session() as db:
                await mcp_tool_observability("get_trade_candidates", ticker=None, user_id=user_id,
                                             latency_ms=int((time.monotonic() - t0) * 1000), success=success,
                                             error_code=error_code, db=db)
        except Exception:
            pass

    wanted = [s.strip().upper() for s in (symbols or "").split(",") if s.strip()]
    try:
        runtime = get_engine_runtime()
        async with async_session() as db:
            out = await trade_candidates.get_trade_candidates(
                db, _get_provider(), runtime, user_id, symbols=wanted or None,
                strategy_key=strategy, dte_min=dte_min, dte_max=dte_max,
            )
    except trade_candidates.CandidatesUnavailable as e:
        await observe(False, "NOT_CONFIGURED")
        return {"error": True, "error_code": "NOT_CONFIGURED", "message": str(e)}
    except Exception as e:
        logger.error(f"get_trade_candidates failed: {e}")
        await observe(False, "UNAVAILABLE")
        return {"error": True, "error_code": "UNAVAILABLE", "message": str(e)}
    await observe(True)
    return out


# ---------------------------------------------------------------------------
# MCP Tool — Schwab connection + poller status (dashboard header pill)
# ---------------------------------------------------------------------------

POLL_INTERVAL_MINUTES = 15  # matches CronTrigger(minute="*/15") in main.py


def _display_iso(dt: Optional[datetime]) -> Optional[str]:
    """Render a datetime as ISO 8601 in the broker display timezone, with offset.

    Poller DB rows are stored naive-UTC; token-manager datetimes are tz-aware
    UTC. Either way we normalize to UTC, convert to the configured display tz
    (default America/Chicago, the feed's zone), and emit an offset so the
    dashboard's JS `new Date()` parses it reliably.
    """
    if dt is None:
        return None
    from zoneinfo import ZoneInfo
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(settings.broker_activity_display_tz)
    except Exception:
        tz = timezone.utc
    return dt.astimezone(tz).isoformat()


@mcp.tool()
async def get_schwab_status() -> dict:
    """Get the Schwab connection and account-activity poller status.

    Powers the dashboard's header pill. Reports whether the Schwab refresh token
    is still valid and for how long, when the poller last ran and what it wrote,
    and where to re-login. The Schwab refresh token expires 7 days after the
    interactive browser login, is pinned to that login, and cannot be renewed
    programmatically — so the pill is the early warning before that cliff.

    Returns:
        A dict: connected (bool), refresh_token_expires_in_seconds (number),
        refresh_token_expires_at (iso), last_sync {started_at, status
        ("ok"|"auth_error"|"error"), fills_written, message}, poller {running,
        interval_minutes}, app_url, as_of. On failure returns
        {"error": true, "error_code": ..., "message": ...} — the shape the pill
        also renders — rather than raising.
    """
    t0 = time.monotonic()
    user_id = _get_mcp_user_id()
    if not user_id:
        return {"error": True, "error_code": "UNAUTHENTICATED",
                "message": "No provisioned user for this token."}

    # Resource URL is https://oa.tmtctech.ai/mcp → app root is https://oa.tmtctech.ai/
    app_url = MCP_RESOURCE_URL.rsplit("/mcp", 1)[0].rstrip("/") + "/"

    try:
        token_mgr = getattr(_provider_factory, "_schwab_token_manager", None)
        if token_mgr is None:
            return {"error": True, "error_code": "TOKEN_MANAGER_UNAVAILABLE",
                    "message": "Schwab token manager not initialized.", "app_url": app_url}

        status = token_mgr.get_status()
        refresh_expires_at = getattr(token_mgr, "_refresh_token_expires_at", None)

        # Last run that actually pulled (ok|error). Skip 'running'/'skipped' so a
        # quiet-market skip or an in-flight run never blanks the pill's last sync.
        last_sync = None
        async with async_session() as db:
            row = (await db.execute(
                select(BrokerSyncRun)
                .where(BrokerSyncRun.status.in_(("ok", "error")))
                .order_by(BrokerSyncRun.started_at.desc())
                .limit(1)
            )).scalar_one_or_none()
            if row is not None:
                msg = row.message or ""
                if row.status == "error":
                    low = msg.lower()
                    sync_status = "auth_error" if (
                        "refresh token" in low or "reconnect" in low
                        or "re-authenticate" in low or "reauth" in low
                    ) else "error"
                else:
                    sync_status = "ok"
                last_sync = {
                    "started_at": _display_iso(row.started_at),
                    "status": sync_status,
                    "fills_written": row.transactions_new,
                    "message": msg or None,
                }

            latency_ms = int((time.monotonic() - t0) * 1000)
            await mcp_tool_observability(
                "get_schwab_status", ticker=None, user_id=user_id,
                latency_ms=latency_ms, success=True, db=db,
            )

        expires_in = status.get("refresh_token_expires_in_seconds") or 0

        return {
            "connected": bool(status.get("connected")),
            "refresh_token_expires_in_seconds": expires_in,
            "refresh_token_expires_at": _display_iso(refresh_expires_at),
            # OTA-857: true inside the warn window so the pill can go amber before
            # the 7-day cliff. Same threshold the daily expiry check uses.
            "expiry_warning": bool(status.get("connected")) and expires_in <= settings.schwab_expiry_warn_seconds,
            "last_sync": last_sync,
            "poller": {
                "running": bool(settings.broker_activity_poll_enabled),
                "interval_minutes": POLL_INTERVAL_MINUTES,
            },
            "app_url": app_url,
            "as_of": _display_iso(datetime.now(timezone.utc)),
        }

    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        try:
            async with async_session() as db:
                await mcp_tool_observability(
                    "get_schwab_status", ticker=None, user_id=user_id,
                    latency_ms=latency_ms, success=False,
                    error_code="STATUS_UNAVAILABLE", db=db,
                )
        except Exception:
            pass
        return {"error": True, "error_code": "STATUS_UNAVAILABLE",
                "message": str(e), "app_url": app_url}
