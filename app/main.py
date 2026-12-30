"""
Options Analyzer API — Main Application

This is the entry point. It wires together:
  - Security: SecretsManager → AuthService → middleware
  - Database: SQLAlchemy models → async sessions
  - Providers: ProviderRegistry → Schwab adapter
  - Routes: Auth, Market Data, Config, (Analysis, Portfolio, Trading later)
  
Run locally:
    uvicorn app.main:app --reload

WHY FastAPI: It's the fastest Python web framework with built-in async support,
automatic API documentation (Swagger UI at /docs), request validation via
Pydantic, and dependency injection. It's the natural choice for a modern
Python API that will serve a web app, Excel Python, and MCP.
"""

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.secrets import SecretsManager
from app.models.session import init_db
from app.auth.dependencies import init_auth
from app.providers.factory import ProviderRegistry
from app.api.market_routes import router as market_router, init_market_routes
from app.api.price_bar_routes import router as price_bar_router
from app.api.config_routes import router as config_router
from app.api.engine_config_routes import router as engine_config_router
from app.api.analysis_routes import router as analysis_router, init_analysis_routes
from app.api.schwab_auth_routes import router as schwab_auth_router, init_schwab_auth_routes
from app.providers.schwab_token_manager import SchwabTokenManager
from app.api.evaluation_routes import router as evaluation_router, init_evaluation_routes
from app.api.user_routes import router as user_router
from app.api.named_watchlist_routes import router as named_watchlist_router, init_named_watchlist_routes
from app.api.identity_routes import router as identity_router, init_identity_routes
from app.auth.session_manager import SessionManager
from app.auth.client_assertion import ClientAssertionBuilder
from app.auth.dependencies import init_session
from app.api.trade_evaluation_routes import router as agent_router, init_agent_routes
from app.api.admin_routes import router as admin_router
from app.api.position_routes import router as position_router, init_position_routes
from app.api.position_monitor_routes import router as agents_router, init_agents_routes, update_next_run_at
from app.api.insight_routes import router as insight_router
from app.api.dashboard_routes import router as dashboard_router
from app.api.health_routes import router as health_router, init_health_routes
from app.api.service_routes import router as service_router, init_service_routes
from app.ai import AnthropicAdapter, FoundryEvalAdapter
from app.api.changelog_routes import router as changelog_router, init_changelog_routes
from app.api.export_routes import router as export_router, init_export_routes
from app.api.account_activity_routes import router as account_activity_router, init_account_activity_routes
from app.middleware.csrf import CSRFMiddleware
from app.api.mcp_routes import MCP_RESOURCE_URL, get_mcp_app, init_mcp_routes, init_mcp_provider, start_mcp_session_manager

# Dev-only test routes — imported and registered only outside production
if settings.app_env != "production":
    from app.api.test_routes import router as test_router, init_test_routes as _init_test_routes  # noqa: E402
from app.agents.telemetry import init_agent_telemetry


# Configure logging
logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

_app_startup_start: float | None = None


def _log_startup_timing(step: str, start_time: float) -> None:
    """Log a structured startup timing event (grep-friendly, pipe-separated)."""
    elapsed_ms = int((time.monotonic() - start_time) * 1000)
    timestamp = datetime.now(timezone.utc).isoformat()
    logger.info(f"STARTUP_TIMING | step={step} | elapsed_ms={elapsed_ms} | timestamp={timestamp}")


def _install_odbc_if_needed():
    """
    Install ODBC Driver 18 for SQL Server on Azure App Service Linux containers.

    App Service Python images don't pre-install ODBC Driver 18. Rather than
    using a bash startup script (which loses the Python venv PATH), we install
    it here — after Python is already running — via subprocess. This runs
    synchronously at startup before any DB connections are attempted.

    No-op on Windows or systems without apt-get (local dev).
    """
    if sys.platform != "linux" or not shutil.which("apt-get"):
        return

    odbc_lib_dir = "/opt/microsoft/msodbcsql18/lib64"
    try:
        if os.path.isdir(odbc_lib_dir) and any(
            f.startswith("libmsodbcsql-18") for f in os.listdir(odbc_lib_dir)
        ):
            logger.info("ODBC Driver 18: already installed")
            return
    except OSError:
        pass

    logger.info("ODBC Driver 18: not found — installing (this takes ~60s)...")

    r = subprocess.run(
        ["curl", "-fsSL", "https://packages.microsoft.com/keys/microsoft.asc",
         "-o", "/etc/apt/trusted.gpg.d/microsoft.asc"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        logger.error(f"ODBC install: MS signing key download failed: {r.stderr.strip()}")
        return

    if os.path.exists("/etc/debian_version"):
        with open("/etc/debian_version") as f:
            deb_ver = f.read().strip().split(".")[0]
        repo_url = f"https://packages.microsoft.com/config/debian/{deb_ver}/prod.list"
    else:
        r2 = subprocess.run(["lsb_release", "-rs"], capture_output=True, text=True)
        ubuntu_ver = r2.stdout.strip() if r2.returncode == 0 else "22.04"
        repo_url = f"https://packages.microsoft.com/config/ubuntu/{ubuntu_ver}/prod.list"

    r = subprocess.run(
        ["curl", "-fsSL", repo_url, "-o", "/etc/apt/sources.list.d/mssql-release.list"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        logger.error(f"ODBC install: MS apt repo setup failed: {r.stderr.strip()}")
        return

    subprocess.run(["apt-get", "update", "-qq"], capture_output=True, text=True)

    env = {**os.environ, "ACCEPT_EULA": "Y"}
    r = subprocess.run(
        ["apt-get", "install", "-y", "-qq", "msodbcsql18"],
        env=env, capture_output=True, text=True,
    )
    if r.returncode != 0:
        logger.error(f"ODBC install: apt-get install failed: {r.stderr.strip()}")
    else:
        logger.info("ODBC Driver 18: installed successfully")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application startup and shutdown logic.
    
    WHY lifespan: FastAPI's lifespan context manager runs code once at
    startup (before any requests) and once at shutdown (after all requests
    finish). This is where we initialize singletons like the database,
    secrets manager, and provider factory.
    """
    # --- STARTUP ---
    global _app_startup_start
    _app_startup_start = time.monotonic()
    logger.info(f"Starting {settings.app_name} v{settings.app_version}")
    _log_startup_timing("app_start", _app_startup_start)
    _log_startup_timing("routers_registered", _app_startup_start)

    # 0a. Fail-fast: skip_auth must never be True in production (OTA-538)
    if settings.skip_auth and settings.app_env == "production":
        raise RuntimeError(
            "FATAL: skip_auth=True is not permitted in production. "
            "Disable skip_auth or set APP_ENV to a non-production value."
        )

    # 0. Install ODBC Driver 18 if on Azure App Service Linux (needed for Azure SQL)
    _install_odbc_if_needed()

    # 1. Initialize database tables (with timeout — Alembic can hang on F1 tier)
    try:
        await asyncio.wait_for(init_db(), timeout=30.0)
        logger.info("Database initialized")
    except asyncio.TimeoutError:
        logger.warning("init_db() timed out after 30s — skipping migrations (DB likely already at head)")
    except Exception as exc:
        logger.warning("init_db() failed: %s — app starting without migration check", exc)
    _log_startup_timing("database_connected", _app_startup_start)

    # 1b. Populate api_symbol cache (OTA-672) — must follow init_db()
    from app.services.symbol_cache import start_symbol_cache_refresh_task
    symbol_cache_task = await start_symbol_cache_refresh_task()
    _log_startup_timing("symbol_cache_loaded", _app_startup_start)

    # 2. Initialize secrets manager (Key Vault or .env fallback)
    secrets_manager = SecretsManager(vault_url=settings.azure_keyvault_url)

    # 2a. Fail-loud: required secrets must exist in production (OTA-538)
    if settings.app_env == "production":
        _required_secrets = [
            "jwt-signing-key",
            "session-encryption-key",
            "schwab-app-key",
            "schwab-app-secret",
        ]
        missing = [s for s in _required_secrets if not secrets_manager.get(s)]
        if missing:
            raise RuntimeError(
                f"FATAL: Required secrets missing from Key Vault: {', '.join(missing)}. "
                "The app cannot start safely without these secrets."
            )
        logger.info(f"Required secrets validated: {len(_required_secrets)} OK")

    # 2b. Initialize MCP auth (Entra OAuth 2.1 Resource Server — OTA-605)
    init_mcp_routes(secrets_manager)

    # Verify mcp-entra-client-secret is accessible (used by OTA-609 connector config)
    _mcp_secret = secrets_manager.get("mcp-entra-client-secret")
    if _mcp_secret:
        logger.info("MCP: mcp-entra-client-secret accessible in Key Vault")
    else:
        logger.warning(
            "MCP: mcp-entra-client-secret not found in Key Vault — "
            "claude.ai connector configuration (OTA-609) will need it"
        )

    # 2c. Initialize changelog routes (deploy recording token from Key Vault)
    init_changelog_routes(secrets_manager)

    # 3. Initialize auth system with secrets
    init_auth(secrets_manager)
    logger.info("Auth system initialized")

    # 3b. Initialize BFF session manager + client assertion builder (OTA-461/462)
    assertion_builder = None
    session_manager = None
    if settings.entra_client_id and settings.azure_keyvault_url:
        assertion_builder = ClientAssertionBuilder(
            vault_url=settings.azure_keyvault_url,
            cert_name="entra-bff-cert",
            client_id=settings.entra_client_id,
        )
        logger.info("BFF: ClientAssertionBuilder initialized (entra-bff-cert)")
    else:
        logger.warning(
            "BFF: ENTRA_CLIENT_ID or AZURE_KEYVAULT_URL not set — "
            "certificate-based assertion disabled (OIDC login will not work)"
        )

    session_manager = SessionManager(secrets_manager, assertion_builder)
    init_session(session_manager)
    init_identity_routes(session_manager, assertion_builder, secrets_manager)
    logger.info("BFF: SessionManager initialized")

    # 4. Initialize provider factory
    provider_factory = ProviderRegistry(secrets_manager)
    init_market_routes(provider_factory)
    init_analysis_routes(provider_factory)
    init_position_routes(provider_factory)
    init_named_watchlist_routes(provider_factory)
    init_export_routes(provider_factory)
    init_mcp_provider(provider_factory)
    # OTA-adapter engine path (options_chain / directional / position_health)
    # resolves the live market-data provider via _shared.schwab_client, which
    # holds its OWN registry handle. Without this wiring the engine-backed
    # screening routes (/analyze/scorecard, /analyze/verticals, /analyze/directional)
    # raise "ProviderRegistry not initialised — call init_registry() at startup".
    from app.ota_adapters._shared.schwab_client import init_registry as init_ota_adapter_registry
    init_ota_adapter_registry(provider_factory)
    if settings.app_env != "production":
        _init_test_routes(provider_factory)

    # 5. Initialize Schwab OAuth token manager + proactive background refresh
    schwab_token_manager = SchwabTokenManager(secrets_manager)
    init_schwab_auth_routes(schwab_token_manager)
    init_service_routes(schwab_token_manager)
    provider_factory.init_schwab(schwab_token_manager)
    token_refresh_task = asyncio.create_task(schwab_token_manager.start_background_refresh())
    logger.info("Schwab OAuth token manager initialized (background refresh started)")

    # 5b. Account activity poller (OTA-855) — Trader API transactions, orders and fill
    #     context into the broker_* tables. Scheduled below with the position monitor.
    account_activity_sync = None
    if settings.broker_activity_poll_enabled:
        try:
            from app.agents.account_activity_sync import AccountActivitySync
            account_activity_sync = AccountActivitySync(
                provider_factory.get_account_activity(settings.default_market_data_provider)
            )
            logger.info("Account activity poller ready")
        except Exception as e:
            logger.warning(f"Account activity poller disabled: {e}")

    # 5c. Entry signal monitor — the one-minute loop behind the get_signals MCP tool.
    #     Scheduled below with the other jobs; off unless signal_monitor_enabled is set.
    signal_monitor = None
    if settings.signal_monitor_enabled:
        try:
            from app.agents.signal_monitor import SignalMonitor
            signal_monitor = SignalMonitor(provider_factory.get_market_data(settings.default_market_data_provider))
            logger.info("Entry signal monitor ready")
        except Exception as e:
            logger.warning(f"Entry signal monitor disabled: {e}")
    from app.api.mcp_routes import init_mcp_signal_monitor
    init_mcp_signal_monitor(signal_monitor)

    logger.info(f"Provider registry initialized. Available: {provider_factory.list_providers()}")
    _log_startup_timing("providers_initialized", _app_startup_start)

    # 6. Initialize unified AI adapter (single adapter for both agent + eval routes)
    #    Prefers Foundry (FOUNDRY_ENDPOINT + foundry-api-key from Key Vault).
    #    Falls back to Anthropic direct (ANTHROPIC_API_KEY from Key Vault).
    ai_adapter = None
    foundry_endpoint = settings.foundry_endpoint
    foundry_api_key = secrets_manager.get("foundry-api-key")
    if foundry_endpoint and foundry_api_key:
        ai_adapter = FoundryEvalAdapter(
            api_key=foundry_api_key,
            endpoint=foundry_endpoint,
            model=settings.foundry_model,
        )
        logger.info(f"AI adapter: Foundry httpx ({foundry_endpoint})")
    else:
        api_key = secrets_manager.get("anthropic-api-key")
        if api_key:
            ai_adapter = AnthropicAdapter(api_key=api_key)
            logger.info("AI adapter: Anthropic (direct)")
        else:
            logger.warning(
                "AI adapter: neither Foundry nor Anthropic configured — "
                "agent routes and /evaluate/structured will return 503"
            )

    if ai_adapter:
        init_agent_routes(ai_adapter)
        init_evaluation_routes(ai_adapter)

    # 6c. Register hard gates (OTA-502+). Gates must be registered ONCE at startup,
    #     in evaluation order. First triggered gate wins (first-match-wins).
    from app.analysis.hard_gates import register_gate
    from app.analysis.hard_gates.earnings_gate import EarningsInWindowGate
    from app.analysis.hard_gates.negative_ev_gate import NegativeEVGate
    from app.analysis.hard_gates.dte_gate import DTEGate
    from app.analysis.hard_gates.credit_debit_gate import CreditDebitQualityGate
    register_gate(EarningsInWindowGate())      # OTA-502: earnings-in-window (first — catalyst risk)
    register_gate(NegativeEVGate())            # OTA-503: negative EV (second — math quality gate)
    register_gate(DTEGate())                   # OTA-780: DTE hard filter + 8-13 warning penalty
    register_gate(CreditDebitQualityGate())    # OTA-780: credit/debit quality gate
    logger.info("Hard gates registered: earnings_in_window, negative_ev, dte_filter, credit_debit_quality")

    # 6d. Hydrate the Insight Engine config from Azure SQL + wire the bronze sink
    #     (OTA-818 + OTA-758). Reads the five engine_* tables once, runs the
    #     OTA-699 fail-closed validator, captures the config-version hash, and
    #     stashes the resolved per-strategy RuleSets + injected sink behind a
    #     module-level accessor (get_engine_runtime). Mirrors the hard-gate
    #     registry pattern above.
    #
    #     DESIGN INTENT (restored OTA-840): hydration is LOUD and FATAL again.
    #     init_engine_runtime now validates per consumer_surface (OTA-840 mechanism a):
    #     a whole-engine invariant fault (junction FK / registry drift) or a fault in
    #     a REQUIRED surface (SCREENING) raises and crash-loops the app — the §6.6
    #     fail-closed contract. A fault in an OPTIONAL surface (DIRECTIONAL) degrades
    #     that surface alone (pruned from the runtime) while screening still serves.
    #     The OTA-830 try/except that swallowed all hydration failures is removed:
    #     a screening/whole-engine fault must never boot silently into a dead engine.
    from app.models.session import async_session as _engine_session_factory
    from app.ota_adapters.engine_runtime import init_engine_runtime
    _engine_runtime = await init_engine_runtime(_engine_session_factory)
    logger.info(
        "Insight Engine config hydrated: config_version=%s, %d strategies resolved",
        _engine_runtime.config_version,
        len(_engine_runtime.config.rule_sets),
    )

    # 7. Initialize OpenTelemetry → Application Insights (agent observability)
    appinsights_cs = secrets_manager.get("applicationinsights-connection-string")
    init_agent_telemetry(appinsights_cs)

    # 8. APScheduler: the Position Monitor Agent (4:15pm ET) and the account activity
    #    poller (every 15 minutes in market hours) share one scheduler.
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    scheduler = AsyncIOScheduler()
    _eval_adapter_for_monitor = ai_adapter if (foundry_endpoint and foundry_api_key) else None
    if _eval_adapter_for_monitor is not None:
        from app.agents.position_monitor import PositionMonitorAgent
        from app.providers.schwab_context_source import SchwabPriceContextSource

        # Build context source list — grows as new sources are added
        schwab_provider = provider_factory.get_market_data(
            settings.default_market_data_provider
        ) if settings.default_market_data_provider == "schwab" else None
        context_sources = []
        if schwab_provider is not None:
            context_sources.append(SchwabPriceContextSource(schwab_provider))

        position_monitor = PositionMonitorAgent(
            ai_adapter=_eval_adapter_for_monitor,
            context_sources=context_sources,
        )

        # Scheduled job — runs at 4:15pm ET Mon-Fri after market close
        async def _scheduled_monitor_run():
            from app.models.session import async_session
            async with async_session() as db:
                try:
                    result = await position_monitor.run(db=db)
                    logger.info(
                        f"Scheduled position monitor: {result.positions_processed} positions, "
                        f"{result.insights_triggered} escalations"
                    )
                except Exception as e:
                    logger.error(f"Scheduled position monitor failed: {e}")

        trigger = CronTrigger(
            day_of_week="mon-fri",
            hour=16,
            minute=15,
            timezone="America/New_York",
        )
        scheduler.add_job(_scheduled_monitor_run, trigger, id="position_monitor")
    else:
        logger.warning(
            "Position Monitor Agent: no eval adapter configured — "
            "agent disabled (set FOUNDRY_ENDPOINT + foundry-api-key)"
        )

    if account_activity_sync is not None:
        # Fires every 15 minutes from 09:00 to 16:45 ET; the run itself stands down
        # before 09:30, so the first pull is at the open and the last at 16:45.
        async def _scheduled_activity_run():
            from app.models.session import async_session
            async with async_session() as db:
                try:
                    result = await account_activity_sync.run(db=db, trigger="schedule")
                    if result.status != "skipped":
                        logger.info(
                            f"Scheduled account activity sync: {result.status}, "
                            f"{result.transactions_new} new fills, {result.orders_upserted} orders, "
                            f"{result.contexts_captured} contexts"
                        )
                except Exception as e:
                    logger.error(f"Scheduled account activity sync failed: {e}")
                job = scheduler.get_job("account_activity")
                _refresh_activity_next_run(job.next_run_time if job else None)

        scheduler.add_job(
            _scheduled_activity_run,
            CronTrigger(day_of_week="mon-fri", hour="9-16", minute="*/15", timezone="America/New_York"),
            id="account_activity",
            max_instances=1,
            coalesce=True,
        )

    if signal_monitor is not None:
        # Fires ten seconds into every minute from 09:00 to 15:59 ET, so the minute
        # bar that just closed is published; the run itself stands down before 09:35
        # and after an early close.
        async def _scheduled_signal_run():
            from app.models.session import async_session
            async with async_session() as db:
                try:
                    result = await signal_monitor.run(db=db, trigger="schedule")
                    every = settings.trade_candidates_log_minutes
                    if result.status == "ok" and every > 0 and datetime.now(timezone.utc).minute % every == 0:
                        from app.ota_adapters.engine_runtime import get_engine_runtime
                        from app.services.trade_candidates import log_trade_candidates
                        await log_trade_candidates(
                            db, provider_factory.get_market_data(settings.default_market_data_provider),
                            get_engine_runtime(),
                        )
                except Exception as e:
                    logger.error(f"Scheduled signal monitor run failed: {e}")

        scheduler.add_job(
            _scheduled_signal_run,
            CronTrigger(day_of_week="mon-fri", hour="9-15", minute="*", second=10, timezone="America/New_York"),
            id="signal_monitor",
            max_instances=1,
            coalesce=True,
        )

    # OTA-857: daily pre-open check that warns before the Schwab refresh-token
    # 7-day cliff (the reactive first-auth_error alert lives in the poller).
    # Runs every day — the cliff does not respect market days — and only alerts
    # inside settings.schwab_expiry_warn_seconds of expiry.
    async def _scheduled_schwab_expiry_check():
        try:
            from app.agents.schwab_expiry_alert import check_expiry_and_alert
            check_expiry_and_alert(schwab_token_manager, settings.schwab_expiry_warn_seconds)
        except Exception as e:
            logger.error(f"Scheduled Schwab expiry check failed: {e}")

    scheduler.add_job(
        _scheduled_schwab_expiry_check,
        CronTrigger(hour=8, minute=30, timezone="America/New_York"),
        id="schwab_expiry_check",
    )

    if scheduler.get_jobs():
        scheduler.start()
    else:
        scheduler = None

    # Expose next fire times to the status endpoints
    if _eval_adapter_for_monitor is not None and scheduler is not None:
        job = scheduler.get_job("position_monitor")
        next_run = job.next_run_time if job else None
        init_agents_routes(position_monitor, next_run_at=next_run)
        logger.info(
            f"Position Monitor Agent ready. "
            f"Next scheduled run: {next_run}"
        )
    else:
        init_agents_routes(None)

    def _refresh_activity_next_run(next_at):
        from app.api.account_activity_routes import init_account_activity_routes as _init
        _init(account_activity_sync, next_run_at=next_at)

    if account_activity_sync is not None and scheduler is not None:
        job = scheduler.get_job("account_activity")
        _refresh_activity_next_run(job.next_run_time if job else None)
        logger.info(f"Account activity poller scheduled. Next run: {job.next_run_time if job else None}")
    else:
        init_account_activity_routes(None)

    # 9. Wire health routes — inject startup time + token manager for uptime/Schwab checks
    init_health_routes(_app_startup_start, schwab_token_manager)

    # 10. Start MCP session manager (OTA-605)
    # FastAPI does not propagate lifespan to mounted sub-apps, so we start it explicitly.
    mcp_session_ctx = await start_mcp_session_manager()
    logger.info("MCP session manager started (ota-market-data at /mcp)")

    logger.info(f"{settings.app_name} ready at http://{settings.host}:{settings.port}")
    _log_startup_timing("startup_complete", _app_startup_start)

    yield  # App runs here

    # --- SHUTDOWN (OTA-543: Resource Shutdown Discipline) ---
    # Order: scheduler first (let in-progress jobs finish), then background
    # tasks, then long-lived HTTP clients, then provider cache, then DB engine.

    # 0. MCP session manager (OTA-605)
    try:
        await mcp_session_ctx.__aexit__(None, None, None)
        logger.info("Shutdown: MCP session manager stopped")
    except Exception as e:
        logger.warning(f"Shutdown: MCP session manager exit: {e}")

    # 1. APScheduler — wait for in-progress jobs to complete
    if scheduler is not None:
        scheduler.shutdown(wait=True)
        logger.info("Shutdown: APScheduler stopped (in-progress jobs completed)")

    # 1.5. Symbol cache refresh task (OTA-672)
    if not symbol_cache_task.done():
        symbol_cache_task.cancel()
        try:
            await asyncio.wait_for(symbol_cache_task, timeout=2.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    logger.info("Shutdown: Symbol cache refresh task stopped")

    # 2. Token refresh background task — cancel with grace period
    if not token_refresh_task.done():
        token_refresh_task.cancel()
        try:
            await asyncio.wait_for(token_refresh_task, timeout=5.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    logger.info("Shutdown: Token refresh task stopped")

    # 3. AI adapter httpx client
    if ai_adapter is not None and hasattr(ai_adapter, "close"):
        await ai_adapter.close()
        logger.info("Shutdown: AI adapter closed")

    # 4. Provider cache
    await provider_factory.clear_cache()

    # 5. Async DB engine
    from app.models.session import engine as _db_engine
    await _db_engine.dispose()
    logger.info("Shutdown: DB engine disposed")

    logger.info(f"{settings.app_name} shut down")


# Create the FastAPI app
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Options analysis, portfolio tracking, and trading tools",
    lifespan=lifespan,
    redirect_slashes=False,
)

# --- CORS ---
# Allows the web frontend to call the API from a different origin
# We will change this when we deploy to production to something like https://yourapp.azurestaticapps.net

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# CSRF protection for BFF session-cookie auth (OTA-463).
# Validates X-CSRF-Token header on state-changing requests that carry a session cookie.
# The session manager is resolved lazily inside the middleware so this can be registered
# before the lifespan starts (where the session manager is created).
app.add_middleware(CSRFMiddleware)



# --- ROUTES ---
app.include_router(identity_router, prefix="/api/v1")
app.include_router(market_router, prefix="/api/v1")
app.include_router(price_bar_router, prefix="/api/v1")
app.include_router(config_router, prefix="/api/v1")
app.include_router(engine_config_router, prefix="/api/v1")
app.include_router(analysis_router, prefix="/api/v1")
app.include_router(schwab_auth_router, prefix="/api/v1")
app.include_router(evaluation_router, prefix="/api/v1")
app.include_router(user_router, prefix="/api/v1")
app.include_router(named_watchlist_router, prefix="/api/v1")
app.include_router(agent_router, prefix="/api/v1")
app.include_router(admin_router, prefix="/api/v1")
app.include_router(position_router, prefix="/api/v1")
app.include_router(agents_router, prefix="/api/v1")
app.include_router(insight_router, prefix="/api/v1")
app.include_router(dashboard_router, prefix="/api/v1")
app.include_router(service_router, prefix="/api/v1")
app.include_router(health_router, prefix="/api/v1")
app.include_router(changelog_router, prefix="/api/v1")
app.include_router(export_router, prefix="/api/v1")
app.include_router(account_activity_router, prefix="/api/v1")
if settings.app_env != "production":
    app.include_router(test_router, prefix="/api/v1/test")

# --- MCP Server (OTA-605) ---
# Mounted as ASGI sub-app at /mcp. Entra OAuth 2.1 Resource Server auth is handled
# by the MCP SDK's BearerAuthBackend + RequireAuthMiddleware inside the sub-app —
# the BFF cookie/CSRF path does not apply.
# Canonical URL: /mcp/ (with trailing slash). Starlette Mount strips the /mcp prefix
# and passes / to the sub-app's internal route. Configure the claude.ai connector
# with the trailing-slash URL: https://oa.tmtctech.ai/mcp/
#
# claude.ai's connector UI drops the trailing slash, so it calls the bare /mcp,
# which would otherwise fall through to the SPA catch-all (200 HTML) and the MCP
# handshake never starts. Rewrite the bare path to the canonical /mcp/ at the ASGI
# layer — NOT an HTTP redirect. A 307 would risk the client dropping the bearer
# token on the hop (many HTTP clients strip Authorization across redirects), which
# breaks the authenticated Streamable HTTP calls after OAuth completes. A pure ASGI
# path rewrite keeps every header intact and does not buffer streaming responses.
class _McpBarePathRewrite:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            scope["raw_path"] = b"/mcp/"
        await self.app(scope, receive, send)


app.add_middleware(_McpBarePathRewrite)
app.mount("/mcp", get_mcp_app())


# --- OAuth Protected Resource Metadata (RFC 9728) ---
# Discovery endpoint for MCP auth — reachable without auth so clients can
# discover the authorization server before obtaining a token.
#
# claude.ai requires `resource` to equal the connector URL exactly (including
# the /mcp path, no trailing slash). When it does not, claude.ai treats
# discovery as failed and falls back to <origin>/authorize — which the SPA
# catch-all below answers with index.html, so the user lands on the OTA login
# page instead of Entra. The scope is advertised with the same URL prefix
# because Entra rejects a `resource`/`scope` pair whose prefixes differ
# (AADSTS9010010); the MCP URL must therefore also be an Application ID URI on
# the ota-mcp-server app registration.
_PRM_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _protected_resource_metadata() -> dict:
    return {
        "resource": MCP_RESOURCE_URL,
        "authorization_servers": [
            f"https://login.microsoftonline.com/{settings.entra_tenant_id}/v2.0"
        ],
        "scopes_supported": [
            f"{MCP_RESOURCE_URL}/{settings.entra_mcp_required_scope}"
        ],
        "bearer_methods_supported": ["header"],
        "resource_name": "OTA market data (ota-market-data)",
    }


@app.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource_metadata():
    """RFC 9728 OAuth Protected Resource Metadata for the MCP server."""
    return JSONResponse(_protected_resource_metadata(), headers=_PRM_HEADERS)


@app.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource_metadata_root():
    """Root-path fallback claude.ai probes when the path-specific document fails."""
    return JSONResponse(_protected_resource_metadata(), headers=_PRM_HEADERS)


@app.get("/.well-known/{path:path}")
async def well_known_not_found(path: str):
    """Every other /.well-known/* probe is a real 404, never SPA HTML.

    OTA is not an authorization server: it has no /.well-known/oauth-authorization-server
    or /.well-known/openid-configuration. A 200 text/html from the SPA catch-all
    makes OAuth clients believe discovery succeeded and then fail on parsing.
    """
    return JSONResponse({"detail": "Not Found"}, status_code=404, headers=_PRM_HEADERS)


# --- Health Check ---
@app.get("/health")
async def health_check():
    """Simple health check for monitoring and load balancers."""
    return {
        "status": "healthy",
        "app": settings.app_name,
        "version": settings.app_version,
    }


# --- Static Frontend (must be LAST — catch-all for SPA routing) ---
from pathlib import Path
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

_static_dir = Path(__file__).resolve().parent.parent / "static"

if _static_dir.is_dir() and (_static_dir / "index.html").exists():
    # Serve static assets (JS, CSS, images) from /assets/
    app.mount("/assets", StaticFiles(directory=str(_static_dir / "assets")), name="static-assets")

    # SPA fallback: any non-API path serves index.html
    @app.get("/{path:path}")
    async def spa_fallback(path: str):
        """Serve the React SPA. API routes take priority (registered first)."""
        file_path = _static_dir / path
        if file_path.is_file() and ".." not in path:
            return FileResponse(str(file_path))
        return FileResponse(str(_static_dir / "index.html"))
