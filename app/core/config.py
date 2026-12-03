"""
Application settings loaded from environment variables.

WHY: pydantic-settings gives us validated, typed configuration that loads
from .env files in development and from environment variables in production.
This is the non-secret config. Secrets (API tokens, JWT keys) come from
the SecretsManager which talks to Azure Key Vault.
"""

from pydantic_settings import BaseSettings
from pydantic import Field
from typing import Optional


class Settings(BaseSettings):
    # --- App ---
    app_name: str = "Options Analyzer"
    app_version: str = "0.1.0"
    debug: bool = False
    app_env: str = "development"  # Set APP_ENV=production in Azure to gate dev-only endpoints

    skip_auth: bool = False  # Set to true in .env to bypass auth during development

    # --- Server ---
    host: str = "0.0.0.0"
    port: int = 8000

    # --- Database ---
    # SQLite for now; swap to PostgreSQL connection string later
    database_url: str = "sqlite+aiosqlite:///./options_analyzer.db"

    # --- Azure Key Vault ---
    # If set, secrets come from Key Vault. If empty, falls back to .env file.
    azure_keyvault_url: Optional[str] = None

    # --- Auth ---
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 30
    # The actual JWT secret comes from SecretsManager, not here

    # --- TOTP / MFA ---
    totp_issuer_name: str = "Options Analyzer"
    # Trade challenge expiry in seconds
    trade_challenge_expire_seconds: int = 120

    # --- Provider Defaults ---
    # Which provider handles each role (can be overridden per-user)
    default_market_data_provider: str = "schwab"
    default_account_provider: Optional[str] = None
    default_trading_provider: Optional[str] = None

    # --- Schwab (non-secret settings) ---
    # App key and secret come from Key Vault ("schwab-app-key", "schwab-app-secret")
    schwab_callback_url: str = "https://127.0.0.1:8000/api/v1/auth/schwab/callback"

    # --- Account activity poller (OTA-855) ---
    # Pulls Schwab transactions and orders into Azure SQL every 15 minutes in market hours
    # and captures the fill context (ATR used, option spread) of each new option fill.
    broker_activity_poll_enabled: bool = True
    # The user the pulled rows belong to (Entra OID = users.id). Empty: the single admin user.
    broker_activity_user_id: Optional[str] = None
    # Labels by the last four digits of the account number, e.g. "7892=Options,1234=IRA".
    broker_account_labels: str = ""
    # Wall-clock zone for the fill rows served to the dashboard (the statement exports use it).
    broker_activity_display_tz: str = "America/Chicago"
    # Warn this many seconds before the Schwab refresh-token 7-day cliff (OTA-857).
    # Default 2 days: the daily expiry check and the get_schwab_status pill both use it.
    schwab_expiry_warn_seconds: int = 172800

    # --- Underlying price bars (OTA-859) ---
    # Default symbols for /market/bars/pull, plus every underlying the caller has traded.
    price_bars_symbols: str = "IWM,SPY,QQQ,GLD,SLV,TLT,META,NVDA,TSLA"
    # Pace for /pricehistory calls. Schwab's working figure is about 120 a minute per app.
    price_bars_calls_per_minute: int = 60
    # NYSE 1:00 p.m. ET closes (session tagging). Add dates from nyse.com as they are published.
    price_bars_early_closes: str = "2026-11-27,2026-12-24"

    # --- Entry signal monitor (one-minute loop over the watchlist) ---
    # Off until switched on per environment: it calls Schwab every minute in market hours.
    signal_monitor_enabled: bool = False
    # Comma list of underlyings to watch. Empty: price_bars_symbols.
    signal_monitor_symbols: str = ""
    # Schwab calls in flight at once during a run.
    signal_monitor_concurrency: int = 4
    # Log every status change to entry_signal_events (OTA-862). Written after the live rows,
    # in its own transaction, so a failure here never stops entry_signals or get_signals.
    signal_monitor_history_enabled: bool = True
    # Judge a shadow variant with the time-of-day volume baseline (same 5m slot over the prior
    # 20 sessions) and log its changes beside the live ones. One extra 5m read per symbol per
    # day, plus a chain read only while the shadow passes and the live gates do not.
    signal_monitor_shadow_enabled: bool = True

    # --- SSL for local HTTPS (Schwab OAuth requires it) ---
    ssl_certfile: Optional[str] = None
    ssl_keyfile: Optional[str] = None

    # --- Rate Limiting ---
    login_max_attempts: int = 5
    login_lockout_minutes: int = 15

    # --- CORS ---
    # Dev origins + production custom domains. Override via CORS_ORIGINS env var in App Service.
    cors_origins: list[str] = [
        "http://localhost:5173",
        "https://localhost:5173",
        "https://127.0.0.1:5173",
        "https://oa.tmtctech.ai",
        "https://oa-dev.tmtctech.ai",
    ]

    # --- Entra ID (Azure AD) Authentication ---
    entra_tenant_id: str = ""
    entra_client_id: str = ""
    entra_cert_thumbprint: str = ""
    entra_redirect_uri_dev: str = "https://127.0.0.1:8000/api/v1/auth/entra/callback"
    entra_redirect_uri_prod: str = "https://oa.tmtctech.ai/api/v1/auth/entra/callback"

    # --- Entra ID — MCP Resource Server (OTA-605) ---
    entra_mcp_client_id: str = ""
    entra_mcp_application_id_uri: str = ""
    entra_mcp_required_scope: str = "mcp.invoke"

    # --- BFF Session Management (OTA-461) ---
    session_ttl_hours: int = 24
    session_cookie_name: str = "ota_session"

    # --- AI Provider ---
    # "anthropic" = direct to Anthropic API (uses ANTHROPIC_API_KEY)
    # "foundry"   = Azure Foundry (uses FOUNDRY_RESOURCE + Entra ID)
    ai_provider: str = "anthropic"

    # --- Anthropic Direct ---
    anthropic_api_key: Optional[str] = None

    # --- Azure Foundry (SDK-based, used by agent routes) ---
    foundry_resource: Optional[str] = None
    foundry_deployment: str = "claude-sonnet-4-6"
    foundry_api_key: Optional[str] = None

    # --- Azure Foundry (httpx-based, used by evaluation routes for structured output) ---
    # Full URL: https://<resource>.services.ai.azure.com/anthropic/v1/messages
    foundry_endpoint: Optional[str] = None
    foundry_model: str = "claude-sonnet-4-6"

    # --- Azure Blob Storage (dashboard media) ---
    azure_storage_account_name: str = "otaunstructured"
    azure_storage_dashboard_container: str = "dashboard-media"
    azure_storage_sas_expiry_minutes: int = 15

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": False,
        "extra": "ignore",
    }


# Singleton instance
settings = Settings()
