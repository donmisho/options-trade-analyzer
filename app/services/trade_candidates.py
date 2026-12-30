"""
Trade candidates — one row per underlying: the contract on the side of the day's
net change nearest the money, and the engine's call on it (GO, WEAK, WAIT, NO).

Reads the signal monitor's current rows and the option chain, builds candidates
with app/ota_adapters/intraday and evaluates them through the Insight Engine.
The account locks (day loss, time windows per account) are not applied here:
they depend on the reader's own fills and stay with the dashboard.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.account_activity_sync import resolve_owner_user_id
from app.agents.schwab_expiry_alert import is_auth_error
from app.agents.signal_monitor import watched_symbols
from app.core.config import settings
from app.insight_engine import evaluate
from app.models.database import EntrySignal
from app.ota_adapters.engine_runtime import build_combined_registry
from app.ota_adapters.intraday import adapter
from app.services.price_bars import early_close_dates
from app.services.symbol_cache import to_api_symbol_cached
from app.services.symbol_normalization import canonicalize

logger = logging.getLogger(__name__)

MAX_SYMBOLS = 30
_CHAIN_STRIKE_RANGE_PCT = 6.0

COLUMNS = [
    "symbol", "call", "why", "score", "price", "net_change", "day_dir",
    "check_day", "check_day_text", "check_trend", "check_trend_text",
    "check_window", "check_window_text", "check_cost", "check_cost_text",
    "option_symbol", "put_call", "expiration", "dte", "strike", "delta", "bid", "ask", "mid",
    "spread_pct", "all_in_pct", "stop_price", "risk", "max_qty", "error",
]


class CandidatesUnavailable(Exception):
    """No INTRADAY strategy is loaded: the seed migration has not run, or the app has not restarted since."""


def intraday_strategies(config: Any) -> list[str]:
    return sorted(k for k, s in config.strategies.items() if s.consumer_surface == adapter.SURFACE)


def resolve_strategy(config: Any, strategy_key: Optional[str]) -> str:
    keys = intraday_strategies(config)
    if not keys:
        raise CandidatesUnavailable("no INTRADAY strategy is loaded")
    if strategy_key is None:
        return adapter.DEFAULT_STRATEGY if adapter.DEFAULT_STRATEGY in keys else keys[0]
    if strategy_key not in keys:
        raise CandidatesUnavailable(f"unknown strategy '{strategy_key}'; loaded: {', '.join(keys)}")
    return strategy_key


async def read_market(db: AsyncSession, provider: Any, user_id: str, symbols: list[str],
                      dte_min: int, dte_max: int) -> list[dict]:
    """Per symbol: its monitor row, price, net change and the chain on the side of that change."""
    rows = {r.symbol: r for r in (await db.execute(
        select(EntrySignal).where(EntrySignal.user_id == user_id))).scalars().all()}
    gate = asyncio.Semaphore(max(int(settings.signal_monitor_concurrency or 1), 1))

    async def one(symbol: str) -> dict:
        row = rows.get(symbol)
        out = {"symbol": symbol, "row": row, "price": None, "net_change": None, "contract": None, "error": None}
        async with gate:
            try:
                api_symbol = to_api_symbol_cached(symbol, "schwab")
                if row is not None and row.net_change is not None and adapter.row_is_current(row, datetime.now(timezone.utc)):
                    out["price"], out["net_change"] = row.price, row.net_change
                else:
                    quote = await provider.get_quote(api_symbol)
                    out["price"], out["net_change"] = quote.get("price"), quote.get("change")
                side = adapter.side_of(out["net_change"])
                if side:
                    chain = await provider.get_chain(
                        symbol=api_symbol, min_dte=dte_min, max_dte=dte_max,
                        strike_range_pct=_CHAIN_STRIKE_RANGE_PCT, option_type=side,
                    )
                    underlying = chain.get("underlying_price") or out["price"]
                    if underlying:
                        out["contract"] = adapter.nearest_money(chain.get("contracts", []), side, underlying, dte_min, dte_max)
            except Exception as e:  # noqa: BLE001 — one bad name must not lose the rest
                logger.warning(f"trade candidates: {symbol}: {e}")
                out["error"] = str(e)[:400]
        return out

    return list(await asyncio.gather(*(one(s) for s in symbols)))


def judge(market: list[dict], *, config: Any, strategy_key: str, user_id: str, now: datetime,
          sink: Any = None, registry: Any = None) -> list[dict]:
    """Run one strategy over the market readings; a sink records every decision."""
    rule_set = config.rule_sets[strategy_key]
    sizes = adapter.sizing(config)
    early = early_close_dates(settings.price_bars_early_closes)
    contracts = [adapter.priced(m["contract"], sizes) for m in market]
    candidates = [
        adapter.build_candidate(symbol=m["symbol"], user_id=user_id, strategy_key=strategy_key, row=m["row"],
                                price=m["price"], net_change=m["net_change"], contract=c, now=now, early_closes=early)
        for m, c in zip(market, contracts)
    ]
    records = evaluate(candidates=candidates, strategy_key=strategy_key, source_app_id="OTA", config=config,
                       registry=registry or build_combined_registry(), sink=sink,
                       null_semantics=adapter.NULL_SEMANTICS)
    out = []
    for m, contract, candidate, record in zip(market, contracts, candidates, records):
        row = {
            "symbol": m["symbol"], "call": record.verdict, "score": record.final_score,
            "price": m["price"], "net_change": m["net_change"], "day_dir": candidate.named_values["day_side"],
            "error": m["error"], **contract, **adapter.describe(candidate, record, rule_set),
        }
        out.append({c: row.get(c) for c in COLUMNS})
    return out


async def get_trade_candidates(db: AsyncSession, provider: Any, runtime: Any, user_id: str, *,
                               symbols: Optional[list[str]] = None, strategy_key: Optional[str] = None,
                               dte_min: Optional[int] = None, dte_max: Optional[int] = None,
                               now: Optional[datetime] = None) -> dict:
    """Current candidates for `symbols` (the monitor's list when none). Nothing is logged."""
    config = runtime.config
    key = resolve_strategy(config, strategy_key)
    strategy = config.strategies[key]
    lo = strategy.dte_min if dte_min is None else dte_min
    hi = strategy.dte_max if dte_max is None else dte_max
    lo, hi = min(lo, hi), max(lo, hi)
    names: list[str] = []
    for s in (symbols or watched_symbols()):
        s = canonicalize(s)
        if s and s not in names:
            names.append(s)
    market = await read_market(db, provider, user_id, names[:MAX_SYMBOLS], lo, hi)
    now = now or datetime.now(timezone.utc)
    rows = judge(market, config=config, strategy_key=key, user_id=user_id, now=now)
    errors = [r["error"] for r in rows if r["error"]]
    return {
        "columns": COLUMNS, "rows": rows, "count": len(rows), "strategy": key,
        "strategies": intraday_strategies(config), "dte_min": lo, "dte_max": hi,
        "config_version": runtime.config_version, "as_of": now.isoformat(timespec="seconds"),
        "truncated": len(names) > MAX_SYMBOLS,
        "auth_error": bool(errors) and any(is_auth_error(e) for e in errors),
    }


async def log_trade_candidates(db: AsyncSession, provider: Any, runtime: Any) -> int:
    """
    Record every INTRADAY strategy's call on the watched names through the engine
    sink (dbo.bronze_evaluations), so algorithms can be compared on the same
    readings. Returns the number of rows judged.
    """
    keys = intraday_strategies(runtime.config)
    if not keys:
        return 0
    user_id = await resolve_owner_user_id(db)
    names = watched_symbols()
    if not user_id or not names:
        return 0
    strategies = [runtime.config.strategies[k] for k in keys]
    markets: dict[tuple[int, int], list[dict]] = {}
    judged = 0
    for key, strategy in zip(keys, strategies):
        window = (strategy.dte_min, strategy.dte_max)
        if window not in markets:
            markets[window] = await read_market(db, provider, user_id, names, *window)
        rows = judge(markets[window], config=runtime.config, strategy_key=key, user_id=user_id,
                     now=datetime.now(timezone.utc), sink=runtime.sink)
        judged += len(rows)
    return judged
