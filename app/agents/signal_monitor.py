"""
Entry signal monitor — the one-minute loop (entries only).

Not an AI agent: plain arithmetic on Schwab price bars. Each minute in the regular
session it reads today's 1-minute bars for every watched underlying, judges the
entry conditions with app/services/entry_signals.py, reads the option chain only
for the names whose underlying gates all pass, and rewrites one row per symbol in
entry_signals. The get_signals MCP tool serves those rows; the dashboard only
displays them.

Signal history (OTA-862): every status change is also appended to
entry_signal_events, for the live gates and for a shadow variant ('slot20') that
judges the push bar's volume against the same 5-minute slot over the prior 20
sessions instead of today's earlier bars. The shadow is logged only: it never
changes entry_signals or get_signals. History is written after the live rows
commit, in its own transaction, so a failure there never stops the live rows.

Schwab calls per run: one /pricehistory per symbol, one more per symbol once a day
for the daily candles behind ATR and the prior close, one more per symbol once a
day for the prior sessions' 5-minute bars behind the shadow baseline, and one
/chains per symbol that is ready (a shadow that passes while the live gates do not
reads its own). Nine symbols is about ten calls a minute against a working limit
of about 120.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.account_activity_sync import resolve_owner_user_id
from app.agents.schwab_expiry_alert import is_auth_error
from app.core.config import settings
from app.models.database import EntrySignal, EntrySignalEvent
from app.services.broker_activity import MARKET_TZ, simple_atr, candle_date, to_float, zone
from app.services.entry_signals import (
    SLOT_MIN_SESSIONS, SLOT_SESSIONS, EntryRules, evaluate_underlying, pick_contract, slot_volume_baseline,
)
from app.services.price_bars import bar_session, early_close_dates, session_close, symbol_list
from app.services.symbol_cache import to_api_symbol_cached
from app.services.symbol_normalization import canonicalize

logger = logging.getLogger(__name__)

# The first run is five minutes after the open, when the first 5-minute bar exists.
_FIRST_RUN = time(9, 35)
# A symbol whose newest 1-minute bar is older than this is not judged.
_STALE_BARS = timedelta(minutes=6)
_DAILY_LOOKBACK_DAYS = 45
_CHAIN_STRIKE_RANGE_PCT = 6.0
# Calendar days of 5-minute bars read once a day for the shadow baseline: 20 sessions and holidays.
_SLOT_LOOKBACK_DAYS = 40
# A failed or empty read of those bars is tried again after this long, not every minute.
_SLOT_RETRY = timedelta(minutes=15)

# The live gates (entry_signals, get_signals) and the logged shadow with the time-of-day volume baseline.
LIVE, SHADOW = "live", "slot20"

# Row fields copied straight from the rules' answer.
_UNDERLYING_FIELDS = (
    "direction", "message", "price", "vwap", "trend_15m", "push", "push_pct_atr", "push_strong",
    "volume_ratio", "atr", "prev_close", "net_change", "atr_used_pct", "range_used_pct",
    "gate_trend", "gate_push", "gate_volume", "gate_room",
)
_CONTRACT_FIELDS = ("gate_contract", "option_symbol", "put_call", "expiration", "dte", "strike", "delta",
                    "option_bid", "option_ask", "option_mid", "spread_pct")
# Fields an entry_signal_events row copies from the answer of its variant.
_EVENT_FIELDS = _UNDERLYING_FIELDS + ("volume_ratio_today", "volume_ratio_slot") + _CONTRACT_FIELDS


@dataclass
class SignalRunResult:
    status: str = "ok"            # ok | skipped | auth_error | error
    message: Optional[str] = None
    symbols: int = 0
    signals: int = 0
    errors: int = 0
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    failed: list = field(default_factory=list)
    logged: int = 0                    # entry_signal_events rows written by this run
    history_error: Optional[str] = None


def _naive_utc(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def watched_symbols() -> list[str]:
    """The configured list, canonical and de-duplicated; price_bars_symbols when none is set."""
    out: list[str] = []
    for sym in symbol_list(settings.signal_monitor_symbols or settings.price_bars_symbols):
        sym = canonicalize(sym)
        if sym not in out:
            out.append(sym)
    return out


def in_signal_hours(now: datetime, early_closes: frozenset = frozenset()) -> bool:
    """Mon–Fri from 09:35 New York to the session close (13:00 on an early close)."""
    local = now.astimezone(zone(MARKET_TZ))
    if local.weekday() >= 5:
        return False
    clock = local.time().replace(tzinfo=None)
    return _FIRST_RUN <= clock < session_close(local.date(), early_closes)


class SignalMonitor:
    """The loop. One instance per app, built in main.py's lifespan."""

    def __init__(self, provider, now=None, rules: Optional[EntryRules] = None):
        self._provider = provider
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.rules = rules or EntryRules()
        self._last_run: Optional[SignalRunResult] = None
        self._running = False
        self._daily: dict = {}        # symbol -> (New York date, atr, prev_close)
        self._slots: dict = {}        # symbol -> (New York date, {slot: mean volume} or None, read at)
        self._logged: dict = {}       # (symbol, variant) -> (status, direction) last logged this session
        self._logged_day = None       # (user_id, New York date) self._logged belongs to

    @property
    def last_run(self) -> Optional[SignalRunResult]:
        return self._last_run

    async def run(self, db: AsyncSession, trigger: str = "schedule", force: bool = False) -> SignalRunResult:
        """Judge every watched symbol once. Outside the session the run stands down unless force is set."""
        now = self._now()
        early = early_close_dates(settings.price_bars_early_closes)
        if not force and not in_signal_hours(now, early):
            self._last_run = SignalRunResult(status="skipped", message="outside the regular session",
                                             started_at=now, finished_at=now)
            return self._last_run
        if self._running:
            return SignalRunResult(status="skipped", message="a run is already in progress", started_at=now, finished_at=now)
        self._running = True
        try:
            result = await self._run(db, now, early)
        except Exception as e:  # noqa: BLE001 — the loop must survive any one bad minute
            logger.error(f"SignalMonitor: run failed: {e}")
            result = SignalRunResult(status="error", message=str(e)[:400], started_at=now)
        finally:
            self._running = False
        result.finished_at = self._now()
        self._last_run = result
        return result

    async def _run(self, db: AsyncSession, now: datetime, early: frozenset) -> SignalRunResult:
        result = SignalRunResult(started_at=now)
        user_id = await resolve_owner_user_id(db)
        if not user_id:
            result.status, result.message = "skipped", "no owner user resolved"
            return result
        symbols = watched_symbols()
        result.symbols = len(symbols)
        if not symbols:
            result.status, result.message = "skipped", "no symbols to watch"
            return result

        gate = asyncio.Semaphore(max(int(settings.signal_monitor_concurrency or 1), 1))
        shadow = bool(settings.signal_monitor_shadow_enabled)

        async def judge(symbol: str) -> dict:
            async with gate:
                try:
                    return await self._judge(symbol, now, early, shadow)
                except Exception as e:  # noqa: BLE001 — recorded on the row
                    failed = {"status": "error", "message": str(e)[:400]}
                    return {LIVE: failed, SHADOW: dict(failed)} if shadow else {LIVE: failed}

        judged = await asyncio.gather(*(judge(s) for s in symbols))
        answers = [j[LIVE] for j in judged]

        auth = next((a["message"] for a in answers if a["status"] == "error" and is_auth_error(a.get("message"))), None)
        existing = {row.symbol: row for row in (await db.execute(
            select(EntrySignal).where(EntrySignal.user_id == user_id))).scalars().all()}
        stamp = _naive_utc(now)
        for symbol, answer in zip(symbols, answers):
            row = existing.get(symbol)
            if row is None:
                row = EntrySignal(user_id=user_id, symbol=symbol, status_since=stamp)
                db.add(row)
            elif (row.status, row.direction) != (answer["status"], answer.get("direction")):
                row.status_since = stamp
            row.status, row.evaluated_at = answer["status"], stamp
            row.last_bar_at = _naive_utc(answer.get("last_bar_utc"))
            row.push_bar_at = _naive_utc(answer.get("push_bar_utc"))
            for name in _UNDERLYING_FIELDS + _CONTRACT_FIELDS:
                setattr(row, name, answer.get(name))
            if answer["status"] == "signal":
                result.signals += 1
            elif answer["status"] == "error":
                result.errors += 1
                result.failed.append(symbol)
        # A symbol taken off the list leaves no row behind.
        for symbol, row in existing.items():
            if symbol not in symbols:
                await db.delete(row)
        await db.commit()

        if settings.signal_monitor_history_enabled:
            try:
                result.logged = await self._log_changes(db, user_id, symbols, judged, now)
            except Exception as e:  # noqa: BLE001 — history must never stop the live rows
                await db.rollback()
                result.history_error = str(e)[:400]
                logger.error(f"SignalMonitor: signal history not written: {e}")

        if auth:
            result.status, result.message = "auth_error", auth
        elif result.errors == len(symbols):
            result.status, result.message = "error", answers[0].get("message")
        elif result.errors:
            result.message = f"failed: {', '.join(result.failed)}"
        logger.info(f"SignalMonitor: {result.status} — {result.symbols} symbols, {result.signals} signals, {result.errors} errors, {result.logged} logged")
        return result

    async def _judge(self, symbol: str, now: datetime, early: frozenset, shadow: bool = False) -> dict:
        """{'live': answer} and, with the shadow on, {'slot20': answer} for one symbol."""
        api_symbol = to_api_symbol_cached(symbol, "schwab")
        local = now.astimezone(zone(MARKET_TZ))
        today = local.date()
        atr, prev_close = await self._daily_levels(symbol, api_symbol, today, now)

        day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        bars = await self._provider.get_bars(api_symbol, "1m", day_start, now, False)
        bars = [b for b in bars if bar_session(datetime.fromtimestamp(int(b["datetime"]) / 1000, tz=timezone.utc), early) == (today, "reg")]

        slots = await self._slot_volumes(symbol, api_symbol, today, day_start, now, early) if shadow else None
        answers = {LIVE: evaluate_underlying(bars, atr, prev_close, now, self.rules, slots, "today")}
        if shadow:
            answers[SHADOW] = evaluate_underlying(bars, atr, prev_close, now, self.rules, slots, "slot")
            if slots is None and answers[SHADOW]["message"] in (None, "no time-of-day volume baseline"):
                answers[SHADOW]["message"] = "time-of-day volume baseline not read"
        last_bar = answers[LIVE].get("last_bar_utc")
        if last_bar is not None and now - last_bar > _STALE_BARS:
            stale = f"newest 1-minute bar is {int((now - last_bar).total_seconds() // 60)} minutes old"
            for answer in answers.values():
                answer.update({"status": "no_data", "message": stale})
            return answers

        chains: dict = {}             # direction -> contracts, so a shadow that agrees reuses the live read
        for answer in answers.values():
            if answer["status"] == "ready":
                await self._pick(answer, api_symbol, chains)
        return answers

    async def _pick(self, answer: dict, api_symbol: str, chains: dict) -> None:
        """Turn a 'ready' answer into 'signal' with its contract, or 'no_contract' with why."""
        direction = answer["direction"]
        if direction not in chains:
            chain = await self._provider.get_chain(
                symbol=api_symbol, min_dte=self.rules.dte_min, max_dte=self.rules.dte_max,
                strike_range_pct=_CHAIN_STRIKE_RANGE_PCT, option_type=direction,
            )
            chains[direction] = chain.get("contracts", [])
        contract, why = pick_contract(chains[direction], direction, self.rules)
        if contract is None:
            answer.update({"status": "no_contract", "gate_contract": False, "message": why})
            return
        answer.update({
            "status": "signal", "gate_contract": True,
            "option_symbol": contract.get("symbol"), "put_call": contract.get("option_type"),
            "expiration": contract.get("expiration"), "dte": contract.get("dte"), "strike": contract.get("strike"),
            "delta": contract.get("delta"), "option_bid": contract.get("bid"), "option_ask": contract.get("ask"),
            "option_mid": contract.get("mid"), "spread_pct": contract.get("spread_pct"),
        })

    async def _slot_volumes(self, symbol: str, api_symbol: str, today: date, day_start: datetime,
                            now: datetime, early: frozenset) -> Optional[dict]:
        """
        The shadow's baseline: slot -> mean 5-minute volume over the prior 20
        sessions, read once per symbol per day. A failed or empty read leaves the
        shadow's volume gate unjudged and is tried again after _SLOT_RETRY; it
        never touches the live answer.
        """
        cached = self._slots.get(symbol)
        if cached and cached[0] == today and (cached[1] or now - cached[2] < _SLOT_RETRY):
            return cached[1]
        try:
            bars = await self._provider.get_bars(api_symbol, "5m", now - timedelta(days=_SLOT_LOOKBACK_DAYS), day_start, False)
            slots = slot_volume_baseline(bars, today, early)
        except Exception as e:  # noqa: BLE001 — the shadow goes without; the live row is unaffected
            logger.warning(f"SignalMonitor: {symbol} 5-minute baseline not read: {e}")
            slots = None
        self._slots[symbol] = (today, slots, now)
        return slots

    def _variant_rules(self, variant: str) -> str:
        rules = {**self.rules.as_dict(), "volume_baseline": "today"}
        if variant == SHADOW:
            rules.update({"volume_baseline": "slot", "volume_slot_sessions": SLOT_SESSIONS,
                          "volume_slot_min_sessions": SLOT_MIN_SESSIONS})
        return json.dumps(rules, sort_keys=True)

    async def _log_changes(self, db: AsyncSession, user_id: str, symbols: list[str], judged: list[dict],
                           now: datetime) -> int:
        """
        Append an entry_signal_events row for each symbol and variant whose status
        or direction differs from the last one logged this New York session, or
        that has none yet this session. Returns how many rows were written.
        """
        today = now.astimezone(zone(MARKET_TZ)).date()
        if self._logged_day != (user_id, today):
            self._logged = await self._load_logged(db, user_id, today)
            self._logged_day = (user_id, today)
        stamp = _naive_utc(now)
        rules = {variant: self._variant_rules(variant) for variant in (LIVE, SHADOW)}
        written: dict = {}
        for symbol, answers in zip(symbols, judged):
            for variant, answer in answers.items():
                state = (answer["status"], answer.get("direction"))
                prev = self._logged.get((symbol, variant))
                if prev == state:
                    continue
                event = EntrySignalEvent(
                    user_id=user_id, symbol=symbol, variant=variant, session_date=today, evaluated_at=stamp,
                    status=state[0], prev_status=prev[0] if prev else None, prev_direction=prev[1] if prev else None,
                    last_bar_at=_naive_utc(answer.get("last_bar_utc")), push_bar_at=_naive_utc(answer.get("push_bar_utc")),
                    rules_json=rules[variant],
                )
                for name in _EVENT_FIELDS:
                    setattr(event, name, answer.get(name))
                db.add(event)
                written[(symbol, variant)] = state
        if written:
            await db.commit()
            self._logged.update(written)
        return len(written)

    async def _load_logged(self, db: AsyncSession, user_id: str, today: date) -> dict:
        """The last logged (status, direction) per symbol and variant this session, after a restart."""
        found = (await db.execute(
            select(EntrySignalEvent.symbol, EntrySignalEvent.variant, EntrySignalEvent.status, EntrySignalEvent.direction)
            .where(EntrySignalEvent.user_id == user_id, EntrySignalEvent.session_date == today)
            .order_by(EntrySignalEvent.id)
        )).all()
        return {(symbol, variant): (status, direction) for symbol, variant, status, direction in found}

    async def _daily_levels(self, symbol: str, api_symbol: str, today: date, now: datetime) -> tuple[Optional[float], Optional[float]]:
        """D ATR (simple, 14 completed sessions) and the prior close, read once per symbol per day."""
        cached = self._daily.get(symbol)
        if cached and cached[0] == today:
            return cached[1], cached[2]
        candles = await self._provider.get_bars(api_symbol, "1d", now - timedelta(days=_DAILY_LOOKBACK_DAYS), now)
        atr, _ = simple_atr(candles, before=today)
        prior = sorted((c for c in candles if (candle_date(c) or today) < today), key=lambda c: int(c["datetime"]))
        prev_close = to_float(prior[-1].get("close")) if prior else None
        if atr is not None and prev_close is not None:
            self._daily[symbol] = (today, atr, prev_close)
        return atr, prev_close
