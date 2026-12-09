"""
Account activity sync (OTA-855).

Every minute in market hours (APScheduler, wired in main.py; the interval is
BROKER_ACTIVITY_POLL_MINUTES, OTA-866) or on demand
(POST /api/v1/account-activity/run), pull the brokerage's record into the
broker_* tables:

  1. Account numbers → broker_accounts (hash, last four digits, label)
  2. TRADE transactions since the last stored one (3-day overlap; 59 days on
     the first run, the Trader API's lookback limit) → broker_transactions,
     new activityIds only
  3. Orders entered in the same window (7-day overlap, so a stop that fired
     or a target that was cancelled updates in place) → broker_orders, upsert
  4. Fill context for new option fills, and for stored fills of the last 3
     days still without one → broker_fill_context: quotes for the
     underlying and the option at this poll, ATR14 from the daily candles
     before the trade date. Fills older than the live window (a backfill) get
     a daily context from the day's own candle instead, marked kind="daily".

The provider is the AccountActivityProvider from the registry; nothing here
names Schwab. Every row carries the owning user's id (Data Isolation Invariant).
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.database import (
    BrokerAccount, BrokerFillContext, BrokerOrder, BrokerSyncRun, BrokerTransaction, User,
)
from app.agents.schwab_expiry_alert import is_auth_error, notify_auth_error
from app.providers.base import AccountActivityProvider
from app.services.broker_activity import (
    daily_context_from_candles, fill_context_values, in_market_hours, minute_context_from_candles,
    normalize_order, normalize_transaction, quote_block, wilder_atr,
)
from app.services.symbol_cache import to_api_symbol_cached

logger = logging.getLogger(__name__)

FIRST_RUN_DAYS = 59          # the Trader API refuses a transactions start older than 60 days
TRANSACTION_OVERLAP = timedelta(days=3)
ORDER_OVERLAP = timedelta(days=7)
# OTA-865: a quote read long after the fill says nothing about the fill. Up to
# LIVE_CONTEXT_WINDOW old, a fill gets the quotes at the poll ("live"). Older, up to
# MINUTE_CONTEXT_WINDOW, it gets the underlying's one-minute bar at the fill ("minute",
# no option quote). Older still, or with no bar, the day's candle ("daily").
LIVE_CONTEXT_WINDOW = timedelta(minutes=30)   # set when the poll was every 15 minutes (two polls); kept, so a short outage still reads live
MINUTE_CONTEXT_WINDOW = timedelta(days=5)
MINUTE_RETRY_WINDOW = timedelta(days=1)       # a failed bar read defers the context this long, then the day's candle stands in
# OTA-866: the poll is every minute, but a stored fill past the live window whose context
# could not be read costs a candles read per underlying and a minute-bar read per day to
# try again. Scheduled runs try those this often, as they did at the 15-minute cadence.
LATE_CONTEXT_RETRY = timedelta(minutes=15)
SESSION_OPEN_UTC, SESSION_CLOSE_UTC = 13, 22   # hours that cover the regular session in either DST state
POLL_MINUTES_MAX = 30


def poll_minutes() -> int:
    """Minutes between scheduled polls: BROKER_ACTIVITY_POLL_MINUTES, held to 1-30."""
    return min(POLL_MINUTES_MAX, max(1, int(settings.broker_activity_poll_minutes or 1)))


def _wants_context(txn) -> bool:
    """Only an option fill with a known underlying gets a context row."""
    return txn.asset_type in ("OPTION", "MULTI") and bool(txn.underlying_symbol)


@dataclass
class SyncResult:
    status: str                       # ok | skipped | error
    run_id: Optional[int] = None
    accounts: int = 0
    transactions_new: int = 0
    transactions_skipped: int = 0     # rows the database refused; the run goes on without them
    orders_upserted: int = 0
    contexts_captured: int = 0
    message: Optional[str] = None
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: Optional[datetime] = None


def _naive_utc(moment: Optional[datetime]) -> Optional[datetime]:
    """The DateTime columns hold naive UTC, as the rest of the schema does."""
    if moment is None:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _aware(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def fit_columns(model, values: dict) -> dict:
    """
    Clip each string to the length of the column it goes into.

    The broker adds values without notice (an ETF share trade arrives with the
    asset type COLLECTIVE_INVESTMENT, 21 characters against a 20-character
    column), and on Azure SQL one over-long value fails the whole insert. The
    full value stays in raw_json.
    """
    for column in model.__table__.columns:
        value, length = values.get(column.name), getattr(column.type, "length", None)
        if isinstance(value, str) and length and len(value) > length:
            logger.warning(f"AccountActivitySync: {model.__tablename__}.{column.name} clipped to {length} characters: {value!r}")
            values[column.name] = value[:length]
    return values


def account_labels() -> dict:
    """{last4: label} from settings.broker_account_labels ('7892=Options,1234=IRA')."""
    out = {}
    for part in (settings.broker_account_labels or "").split(","):
        if "=" in part:
            last4, label = part.split("=", 1)
            if last4.strip() and label.strip():
                out[last4.strip()[-4:]] = label.strip()
    return out


async def resolve_owner_user_id(db: AsyncSession) -> Optional[str]:
    """
    The user the pulled rows belong to. The Schwab login is app-wide (one token
    manager), so the owner is named in settings, or is the single active admin,
    or the single user, in that order. None means the poller stands down.
    """
    if settings.broker_activity_user_id:
        return settings.broker_activity_user_id
    admins = (await db.execute(select(User.id).where(User.role == "admin", User.is_active == True))).scalars().all()  # noqa: E712
    if len(admins) == 1:
        return admins[0]
    everyone = (await db.execute(select(User.id))).scalars().all()
    if len(everyone) == 1:
        return everyone[0]
    return None


class AccountActivitySync:
    """The poller. One instance per app, built in main.py's lifespan."""

    def __init__(self, provider: AccountActivityProvider, now=None):
        self._provider = provider
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._last_run: Optional[SyncResult] = None
        self._running = False
        # OTA-857: fire the refresh-token auth-error alert once per outage, not on
        # every poll. Reset to False by the first successful run.
        self._auth_error_alerted = False
        # OTA-866: when a scheduled run last tried the stored fills past the live window.
        self._late_retry_at: Optional[datetime] = None

    @property
    def last_run(self) -> Optional[SyncResult]:
        return self._last_run

    async def run(self, db: AsyncSession, trigger: str = "schedule", force: bool = False) -> SyncResult:
        """Pull once. Outside market hours the scheduled run stands down unless force is set."""
        now = self._now()
        if not force and not in_market_hours(now):
            result = SyncResult(status="skipped", message="outside market hours", started_at=now, finished_at=now)
            self._last_run = result
            return result
        if self._running:
            result = SyncResult(status="skipped", message="a run is already in progress", started_at=now, finished_at=now)
            return result
        self._running = True
        try:
            return await self._run(db, trigger, now)
        finally:
            self._running = False

    async def _run(self, db: AsyncSession, trigger: str, now: datetime) -> SyncResult:
        user_id = await resolve_owner_user_id(db)
        run = BrokerSyncRun(user_id=user_id, started_at=_naive_utc(now), status="running", trigger=trigger)
        db.add(run)
        await db.commit()
        result = SyncResult(status="running", run_id=run.id, started_at=now)
        if not user_id:
            return await self._finish(db, run, result, "error",
                                      "no owner user: set BROKER_ACTIVITY_USER_ID or keep exactly one admin user")
        try:
            accounts = await self._sync_accounts(db, user_id)
            result.accounts = len(accounts)
            new_transactions: list[BrokerTransaction] = []
            refused: list[str] = []
            window_start = None
            for account in accounts:
                start, added, skipped = await self._sync_transactions(db, user_id, account, now)
                result.transactions_skipped += len(skipped)
                refused.extend(skipped)
                window_start = start if window_start is None or start < window_start else window_start
                new_transactions.extend(added)
                result.transactions_new += len(added)
                result.orders_upserted += await self._sync_orders(db, user_id, account, start - ORDER_OVERLAP, now)
                account.last_synced_at = _naive_utc(now)
                await db.commit()
            run.window_start = _naive_utc(window_start)
            run.window_end = _naive_utc(now)
            # The run's new fills, plus stored fills still waiting for a context.
            new_ids = {t.id for t in new_transactions}
            waiting = [t for t in await self._without_context(db, user_id, now) if t.id not in new_ids]
            waiting = self._waiting_due(waiting, now, trigger)
            result.contexts_captured = await self._capture_contexts(db, user_id, new_transactions + waiting, now)
            note = None
            if refused:
                note = (f"{len(refused)} transaction(s) could not be stored and will be tried again next run: "
                        + "; ".join(refused[:3]))[:1000]
            return await self._finish(db, run, result, "ok", note)
        except Exception as e:
            logger.error(f"AccountActivitySync: run failed: {e}", exc_info=True)
            try:
                await db.rollback()
            except Exception:
                pass
            return await self._finish(db, run, result, "error", str(e)[:1000])

    async def _finish(self, db: AsyncSession, run: BrokerSyncRun, result: SyncResult, status: str, message: Optional[str]) -> SyncResult:
        finished = self._now()
        result.status, result.message, result.finished_at = status, message, finished
        try:
            run = await db.merge(run)
            run.status, run.message, run.finished_at = status, message, _naive_utc(finished)
            run.accounts, run.transactions_new = result.accounts, result.transactions_new
            run.orders_upserted, run.contexts_captured = result.orders_upserted, result.contexts_captured
            await db.commit()
        except Exception as e:
            logger.warning(f"AccountActivitySync: could not record the run: {e}")
        self._last_run = result
        logger.info(
            f"AccountActivitySync: {status} — accounts={result.accounts} transactions_new={result.transactions_new} "
            f"orders_upserted={result.orders_upserted} contexts={result.contexts_captured}"
            + (f" ({message})" if message else "")
        )
        # OTA-857: a poll that fails on the expired refresh token means the feed is
        # now stale. Alert on the first such failure of an outage; a later clean run
        # re-arms it so a future outage alerts again.
        if status == "error" and is_auth_error(message):
            if not self._auth_error_alerted:
                notify_auth_error(message)
                self._auth_error_alerted = True
        elif status == "ok":
            self._auth_error_alerted = False
        return result

    # ------------------------------------------------------------------

    async def _sync_accounts(self, db: AsyncSession, user_id: str) -> list[BrokerAccount]:
        numbers = await self._provider.get_account_numbers()
        labels = account_labels()
        existing = {
            a.account_hash: a for a in (await db.execute(
                select(BrokerAccount).where(BrokerAccount.user_id == user_id, BrokerAccount.provider == "schwab")
            )).scalars().all()
        }
        out = []
        for entry in numbers:
            account_hash = entry.get("hashValue")
            number = str(entry.get("accountNumber") or "")
            if not account_hash:
                continue
            last4 = number[-4:] if number else "????"
            label = labels.get(last4, f"…{last4}")
            account = existing.get(account_hash)
            if account is None:
                account = BrokerAccount(user_id=user_id, provider="schwab", account_hash=account_hash,
                                        account_last4=last4, label=label, is_active=True)
                db.add(account)
            elif account.label != label and last4 in labels:
                account.label = label
            out.append(account)
        await db.commit()
        return [a for a in out if a.is_active]

    async def _sync_transactions(self, db: AsyncSession, user_id: str, account: BrokerAccount, now: datetime):
        latest = (await db.execute(
            select(BrokerTransaction.time).where(BrokerTransaction.account_id == account.id)
            .order_by(BrokerTransaction.time.desc()).limit(1)
        )).scalar_one_or_none()
        start = (_aware(latest) - TRANSACTION_OVERLAP) if latest else (now - timedelta(days=FIRST_RUN_DAYS))
        raw_rows = await self._provider.get_transactions(account.account_hash, start, now)
        known = set((await db.execute(
            select(BrokerTransaction.activity_id).where(
                BrokerTransaction.account_id == account.id, BrokerTransaction.time >= _naive_utc(start) - timedelta(days=1))
        )).scalars().all())
        added, skipped = [], []
        for raw in raw_rows:
            try:
                values = normalize_transaction(raw)
            except Exception as e:
                logger.warning(f"AccountActivitySync: unreadable transaction skipped: {e}")
                continue
            if values["activity_id"] is None or values["activity_id"] in known:
                continue
            values["time"] = _naive_utc(values["time"])
            fit_columns(BrokerTransaction, values)
            txn = BrokerTransaction(user_id=user_id, account_id=account.id, provider="schwab",
                                    captured_at=_naive_utc(now), **values)
            # Each row is committed on its own, so a row the database refuses is
            # left out and logged instead of taking every other fill of the run
            # down with it. It is not marked known: the next run tries it again.
            # A commit per row and not a savepoint: SQL Server answers some errors
            # by rolling back the whole transaction, savepoint or not, which would
            # drop the rows written before the failure while the run counted them.
            db.add(txn)
            try:
                await db.commit()
            except Exception as e:
                reason = str(getattr(e, "orig", None) or e).splitlines()[0][:200]
                logger.error(f"AccountActivitySync: transaction {values['activity_id']} could not be stored, skipped: {e}")
                skipped.append(f"activity {values['activity_id']}: {reason}")
                await self._recover(db)
                continue
            known.add(values["activity_id"])
            added.append(txn)
        return start, added, skipped

    @staticmethod
    async def _recover(db: AsyncSession) -> None:
        """Roll back after a refused row and reload what the session holds: a rollback expires every loaded object."""
        await db.rollback()
        for obj in list(db.sync_session.identity_map.values()):
            await db.refresh(obj)

    async def _without_context(self, db: AsyncSession, user_id: str, now: datetime) -> list[BrokerTransaction]:
        """
        Fills inside the overlap window that have no context row yet: those an
        earlier run stored but could not read the market for (quotes down, or
        the run failed after the fills were written).
        """
        return list((await db.execute(
            select(BrokerTransaction)
            .outerjoin(BrokerFillContext, BrokerFillContext.transaction_id == BrokerTransaction.id)
            .where(BrokerTransaction.user_id == user_id,
                   BrokerTransaction.time >= _naive_utc(now - TRANSACTION_OVERLAP),
                   BrokerFillContext.id.is_(None))
            .order_by(BrokerTransaction.time)
        )).scalars().all())

    def _waiting_due(self, waiting: list[BrokerTransaction], now: datetime, trigger: str) -> list[BrokerTransaction]:
        """
        Of the stored fills still without a context, the ones to try on this run.
        A fill inside the live window is tried every run: one quotes call covers
        them all. A scheduled run tries the older ones once per LATE_CONTEXT_RETRY;
        a manual run tries them all.
        """
        late = [t for t in waiting if _wants_context(t) and now - _aware(t.time) > LIVE_CONTEXT_WINDOW]
        if not late:
            return waiting
        if trigger == "schedule" and self._late_retry_at is not None and now - self._late_retry_at < LATE_CONTEXT_RETRY:
            return [t for t in waiting if t not in late]
        self._late_retry_at = now
        return waiting

    async def _sync_orders(self, db: AsyncSession, user_id: str, account: BrokerAccount, start: datetime, now: datetime) -> int:
        raw_rows = await self._provider.get_orders(account.account_hash, start, now)
        flat = []
        for raw in raw_rows:
            try:
                flat.extend(normalize_order(raw))
            except Exception as e:
                logger.warning(f"AccountActivitySync: unreadable order skipped: {e}")
        if not flat:
            return 0
        ids = [r["order_id"] for r in flat if r["order_id"] is not None]
        existing = {
            o.order_id: o for o in (await db.execute(
                select(BrokerOrder).where(BrokerOrder.account_id == account.id, BrokerOrder.order_id.in_(ids))
            )).scalars().all()
        }
        count = 0
        for values in flat:
            if values["order_id"] is None:
                continue
            values["entered_time"] = _naive_utc(values["entered_time"])
            values["close_time"] = _naive_utc(values["close_time"])
            order = existing.get(values["order_id"])
            if order is None:
                order = BrokerOrder(user_id=user_id, account_id=account.id, provider="schwab", captured_at=_naive_utc(now), **values)
                db.add(order)
                existing[values["order_id"]] = order
                count += 1
            else:
                changed = False
                for key, value in values.items():
                    if key == "raw_json":
                        continue
                    if getattr(order, key) != value and not (key in ("price", "stop_price", "stop_price_offset", "quantity", "filled_quantity", "remaining_quantity", "strike_price") and _same_number(getattr(order, key), value)):
                        setattr(order, key, value)
                        changed = True
                if changed:
                    order.raw_json = values["raw_json"]
                    order.updated_at = _naive_utc(now)
                    count += 1
        await db.commit()
        return count

    async def _capture_contexts(self, db: AsyncSession, user_id: str, transactions: list[BrokerTransaction], now: datetime) -> int:
        """
        Quotes and ATR for every option fill still without a context. A fill older than
        the live window gets the underlying's one-minute bar at the fill instead of a
        quote read too late, and the day's candle when there is no bar.
        """
        fills = [t for t in transactions if _wants_context(t)]
        if not fills:
            return 0
        live = [t for t in fills if now - _aware(t.time) <= LIVE_CONTEXT_WINDOW]
        late = [t for t in fills if t not in live]
        candles: dict[str, list] = {}
        minutes: dict[tuple, list] = {}

        async def candles_for(underlying: str) -> list:
            api_symbol = to_api_symbol_cached(underlying, "schwab")
            if api_symbol not in candles:
                try:
                    candles[api_symbol] = await self._provider.get_daily_candles(api_symbol, months=3)
                except Exception as e:
                    logger.warning(f"AccountActivitySync: candles failed for {api_symbol}: {e}")
                    candles[api_symbol] = []
            return candles[api_symbol]

        async def minute_bars_for(underlying: str, moment: datetime) -> Optional[list]:
            """The fill day's one-minute bars, read once per underlying and day; None when the read failed."""
            api_symbol = to_api_symbol_cached(underlying, "schwab")
            key = (api_symbol, moment.date())
            if key not in minutes:
                day = moment.replace(minute=0, second=0, microsecond=0)
                try:
                    minutes[key] = await self._provider.get_minute_candles(
                        api_symbol, day.replace(hour=SESSION_OPEN_UTC), day.replace(hour=SESSION_CLOSE_UTC))
                except Exception as e:
                    logger.warning(f"AccountActivitySync: minute bars failed for {api_symbol} {moment.date()}: {e}")
                    minutes[key] = None
            return minutes[key]

        count = 0
        if live:
            symbols = sorted({to_api_symbol_cached(t.underlying_symbol, "schwab") for t in live}
                             | {t.option_symbol for t in live if t.option_symbol})
            try:
                quotes = await self._provider.get_quotes(symbols)
            except Exception as e:
                logger.warning(f"AccountActivitySync: quotes failed, live contexts deferred: {e}")
                quotes = None
            if quotes is not None:
                for txn in live:
                    api_symbol = to_api_symbol_cached(txn.underlying_symbol, "schwab")
                    atr, as_of = wilder_atr(await candles_for(txn.underlying_symbol), before=txn.trade_date)
                    values = fill_context_values(
                        _aware(txn.time), now, txn.underlying_symbol, txn.option_symbol,
                        quote_block(quotes, api_symbol), quote_block(quotes, txn.option_symbol), atr, as_of, kind="live",
                    )
                    values["captured_at"] = _naive_utc(now)
                    db.add(BrokerFillContext(user_id=user_id, transaction_id=txn.id, **values))
                    count += 1
        for txn in late:
            series = await candles_for(txn.underlying_symbol)
            if not series:
                continue
            at_fill, kind = None, "daily"
            if now - _aware(txn.time) <= MINUTE_CONTEXT_WINDOW:
                bars = await minute_bars_for(txn.underlying_symbol, _aware(txn.time))
                if bars is None and now - _aware(txn.time) <= MINUTE_RETRY_WINDOW:
                    continue   # a failed read, not a missing bar: the next run tries again
                at_fill = minute_context_from_candles(bars, series, _aware(txn.time)) if bars else None
            if at_fill is not None:
                (quote, atr, as_of), kind = at_fill, "minute"
            else:
                quote, atr, as_of = daily_context_from_candles(series, txn.trade_date)
            values = fill_context_values(_aware(txn.time), now, txn.underlying_symbol, txn.option_symbol, quote, {}, atr, as_of, kind=kind)
            values["captured_at"] = _naive_utc(now)
            db.add(BrokerFillContext(user_id=user_id, transaction_id=txn.id, **values))
            count += 1
        await db.commit()
        return count


def _same_number(a, b) -> bool:
    try:
        if a is None or b is None:
            return a is None and b is None
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return False
