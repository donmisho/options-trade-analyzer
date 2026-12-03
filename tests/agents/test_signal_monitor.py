"""Entry signal monitor: the one-minute run against in-memory SQLite with a fake provider, get_signals,
and the signal history with its time-of-day shadow (OTA-862)."""

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.agents.signal_monitor as signal_monitor
import app.api.mcp_routes as mcp_routes
from app.agents.signal_monitor import SignalMonitor, in_signal_hours, watched_symbols
from app.core.config import settings
from app.models.database import Base, EntrySignal, EntrySignalEvent, User

UTC = timezone.utc
USER = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
OPEN = datetime(2026, 11, 24, 14, 30, tzinfo=UTC)    # Tuesday 09:30 New York
NOW = OPEN + timedelta(minutes=40, seconds=10)       # 10:10:10

_engine = create_async_engine("sqlite+aiosqlite://", echo=False)
_sessions = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)


def ms(moment):
    return int(moment.timestamp() * 1000)


def minute(i, open_, close, volume=100):
    return {"datetime": ms(OPEN + timedelta(minutes=i)), "open": open_, "high": max(open_, close) + 0.01,
            "low": min(open_, close) - 0.01, "close": close, "volume": volume}


def pushing_session(push=0.5, push_volume=300):
    """Drifts up a cent a minute from 100.00, then the 10:05 bar moves `push`."""
    bars, price = [], 100.0
    for i in range(35):
        bars.append(minute(i, price, price + 0.01))
        price += 0.01
    for i in range(35, 40):
        bars.append(minute(i, price, price + push / 5, push_volume))
        price += push / 5
    return bars


def daily_candles():
    """Twenty sessions before 11-24 with a 4.00 range and a 100.00 close: D ATR 4.00."""
    day = datetime(2026, 11, 23, 5, 0, tzinfo=UTC)
    out = []
    while len(out) < 20:
        if day.weekday() < 5:
            out.append({"datetime": ms(day), "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 1000})
        day -= timedelta(days=1)
    return out


def call(dte, delta, bid, ask, symbol="IWM   261201C00100000"):
    return {"symbol": symbol, "expiration": "2026-12-01", "dte": dte, "strike": 100.0, "option_type": "call",
            "bid": bid, "ask": ask, "mid": round((bid + ask) / 2, 4), "delta": delta}


class FakeProvider:
    def __init__(self, minute_bars, chain=None, five_minute=None):
        self.minute_bars = minute_bars       # symbol -> bars, or an Exception
        self.five_minute = five_minute or {} # symbol -> prior sessions' 5-minute bars, or an Exception
        self.chain = chain or []
        self.bar_calls, self.chain_calls = [], []

    async def get_bars(self, symbol, frequency, start, end, extended=True):
        self.bar_calls.append((symbol, frequency))
        if frequency == "1d":
            return daily_candles()
        answer = (self.five_minute if frequency == "5m" else self.minute_bars).get(symbol, [])
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def get_chain(self, symbol, min_dte=0, max_dte=90, strike_range_pct=10.0, option_type=None):
        self.chain_calls.append((symbol, min_dte, max_dte, option_type))
        return {"underlying": symbol, "contracts": self.chain}


@pytest_asyncio.fixture
async def db(monkeypatch):
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with _sessions() as session:
        session.add(User(id=USER, username="a", email="a@example.com", role="admin", is_active=True))
        await session.commit()
    monkeypatch.setattr(settings, "broker_activity_user_id", USER)
    monkeypatch.setattr(settings, "signal_monitor_symbols", "IWM,SPY")
    monkeypatch.setattr(signal_monitor, "to_api_symbol_cached", lambda s, p: s.upper())
    monkeypatch.setattr(signal_monitor, "canonicalize", lambda s: s.upper())
    async with _sessions() as session:
        yield session


async def rows_by_symbol(session):
    session.expire_all()
    return {r.symbol: r for r in (await session.execute(select(EntrySignal))).scalars().all()}


def test_signal_hours():
    assert in_signal_hours(OPEN + timedelta(minutes=5))
    assert not in_signal_hours(OPEN + timedelta(minutes=4))
    assert not in_signal_hours(datetime(2026, 11, 24, 21, 0, tzinfo=UTC))            # 16:00 New York
    assert not in_signal_hours(datetime(2026, 11, 28, 15, 0, tzinfo=UTC))            # Saturday
    early = frozenset({datetime(2026, 11, 27).date()})
    assert in_signal_hours(datetime(2026, 11, 27, 17, 59, tzinfo=UTC), early)        # 12:59 on the early close
    assert not in_signal_hours(datetime(2026, 11, 27, 18, 0, tzinfo=UTC), early)


def test_watched_symbols_fall_back_to_the_price_bar_list(monkeypatch):
    monkeypatch.setattr(signal_monitor, "canonicalize", lambda s: s.upper())
    monkeypatch.setattr(settings, "signal_monitor_symbols", "")
    monkeypatch.setattr(settings, "price_bars_symbols", "iwm, spy,IWM")
    assert watched_symbols() == ["IWM", "SPY"]


@pytest.mark.asyncio
async def test_a_run_writes_one_row_per_symbol_and_reads_the_chain_only_when_ready(db):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session(push=0.05, push_volume=100)},
                            chain=[call(7, 0.55, 2.99, 3.01)])
    result = await SignalMonitor(provider, now=lambda: NOW).run(db)
    assert (result.status, result.symbols, result.signals, result.errors) == ("ok", 2, 1, 0)

    rows = await rows_by_symbol(db)
    iwm, spy = rows["IWM"], rows["SPY"]
    assert iwm.status == "signal" and iwm.direction == "call" and iwm.user_id == USER
    assert iwm.atr == 4.0 and iwm.prev_close == 100.0 and iwm.push_pct_atr == 12.5 and iwm.volume_ratio == 3.0
    assert (iwm.gate_trend, iwm.gate_push, iwm.gate_volume, iwm.gate_room, iwm.gate_contract) == (True,) * 5
    assert iwm.option_symbol == "IWM   261201C00100000" and iwm.dte == 7 and iwm.spread_pct == 0.67
    assert iwm.push_bar_at == (OPEN + timedelta(minutes=35)).replace(tzinfo=None)
    assert spy.status == "watch" and spy.gate_push is False and spy.option_symbol is None
    assert provider.chain_calls == [("IWM", 2, 14, "call")]


@pytest.mark.asyncio
async def test_rows_are_rewritten_not_added_and_daily_levels_are_read_once(db):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session()}, chain=[call(7, 0.55, 2.99, 3.01)])
    clock = {"now": NOW}
    monitor = SignalMonitor(provider, now=lambda: clock["now"])
    await monitor.run(db)
    first = (await rows_by_symbol(db))["IWM"].status_since
    clock["now"] = NOW + timedelta(minutes=1)
    await monitor.run(db)

    rows = await rows_by_symbol(db)
    assert len(rows) == 2
    assert rows["IWM"].status_since == first                                   # still the same signal
    assert rows["IWM"].evaluated_at == (NOW + timedelta(minutes=1)).replace(tzinfo=None)
    assert sum(1 for c in provider.bar_calls if c[1] == "1d") == 2             # once per symbol, not per run


@pytest.mark.asyncio
async def test_no_contract_and_a_dropped_symbol(db, monkeypatch):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session()}, chain=[call(7, 0.55, 2.00, 2.40)])
    monitor = SignalMonitor(provider, now=lambda: NOW)
    await monitor.run(db)
    rows = await rows_by_symbol(db)
    assert rows["IWM"].status == "no_contract" and rows["IWM"].gate_contract is False
    assert rows["IWM"].message == "no call with a spread within 3% of the mid"

    monkeypatch.setattr(settings, "signal_monitor_symbols", "IWM")
    await monitor.run(db)
    assert set(await rows_by_symbol(db)) == {"IWM"}


@pytest.mark.asyncio
async def test_one_failed_symbol_is_an_error_row_and_auth_failure_marks_the_run(db):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": RuntimeError("503 Service Unavailable")},
                            chain=[call(7, 0.55, 2.99, 3.01)])
    result = await SignalMonitor(provider, now=lambda: NOW).run(db)
    rows = await rows_by_symbol(db)
    assert result.status == "ok" and result.errors == 1 and result.message == "failed: SPY"
    assert rows["SPY"].status == "error" and "503" in rows["SPY"].message and rows["IWM"].status == "signal"

    expired = RuntimeError("Schwab refresh token expired. Please re-authenticate.")
    result = await SignalMonitor(FakeProvider({"IWM": expired, "SPY": expired}), now=lambda: NOW).run(db)
    assert result.status == "auth_error"


@pytest.mark.asyncio
async def test_stale_bars_and_out_of_hours(db):
    old = [b for b in pushing_session() if b["datetime"] < ms(OPEN + timedelta(minutes=30))]
    provider = FakeProvider({"IWM": old, "SPY": old})
    await SignalMonitor(provider, now=lambda: NOW).run(db)
    iwm = (await rows_by_symbol(db))["IWM"]
    assert iwm.status == "no_data" and "minutes old" in iwm.message

    night = datetime(2026, 11, 24, 23, 0, tzinfo=UTC)
    result = await SignalMonitor(provider, now=lambda: night).run(db)
    assert result.status == "skipped"
    assert (await SignalMonitor(provider, now=lambda: night).run(db, force=True)).status == "ok"


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        moment = NOW + timedelta(seconds=30)
        return moment if tz else moment.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_get_signals_serves_only_the_callers_rows(db, monkeypatch):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session(push=0.05, push_volume=100)},
                            chain=[call(7, 0.55, 2.99, 3.01)])
    monitor = SignalMonitor(provider, now=lambda: NOW)
    await monitor.run(db)
    db.add(User(id=OTHER, username="b", email="b@example.com", role="user", is_active=True))
    db.add(EntrySignal(user_id=OTHER, symbol="TSLA", status="signal", evaluated_at=NOW.replace(tzinfo=None),
                       status_since=NOW.replace(tzinfo=None)))
    await db.commit()

    @asynccontextmanager
    async def session():
        async with _sessions() as s:
            yield s

    async def no_obs(*args, **kwargs):
        return None

    monkeypatch.setattr(mcp_routes, "async_session", session)
    monkeypatch.setattr(mcp_routes, "mcp_tool_observability", no_obs)
    monkeypatch.setattr(mcp_routes, "_get_mcp_user_id", lambda: USER)
    monkeypatch.setattr(mcp_routes, "datetime", FrozenDatetime)
    mcp_routes.init_mcp_signal_monitor(monitor)
    try:
        out = await mcp_routes.get_signals()
        assert [r["symbol"] for r in out["rows"]] == ["IWM", "SPY"]              # signals first, no other user's row
        assert out["fresh"] is True and out["count"] == 2 and out["source"] == "entry_signals"
        iwm = out["rows"][0]
        assert list(iwm) == out["columns"]
        assert iwm["status"] == "signal" and iwm["age_seconds"] == 30
        assert iwm["evaluated_at"].startswith("2026-11-24T09:10:10")              # Central display zone
        assert iwm["push_bar_at"].startswith("2026-11-24T09:05:00")
        assert out["rules"]["push_min_pct_atr"] == 10.0 and out["rules"]["spread_max_pct"] == 3.0
        assert out["monitor"]["enabled"] is True and out["monitor"]["last_run"]["signals"] == 1

        assert [r["symbol"] for r in (await mcp_routes.get_signals(status="watch"))["rows"]] == ["SPY"]
        assert [r["symbol"] for r in (await mcp_routes.get_signals(symbols="iwm"))["rows"]] == ["IWM"]

        monkeypatch.setattr(mcp_routes, "_get_mcp_user_id", lambda: None)
        assert (await mcp_routes.get_signals())["error_code"] == "UNAUTHENTICATED"
    finally:
        mcp_routes.init_mcp_signal_monitor(None)


# --- Signal history and the time-of-day shadow (OTA-862) ---

NY = ZoneInfo("America/New_York")


def prior_sessions(volume, slots=range(0, 12)):
    """The twenty weekdays before 11-24, each slot at `volume`: the shadow's baseline is `volume` per slot."""
    day, sessions, out = date(2026, 11, 24), 0, []
    while sessions < 20:
        day -= timedelta(days=1)
        if day.weekday() >= 5:
            continue
        sessions += 1
        open_ = datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY)
        out += [{"datetime": ms(open_ + timedelta(minutes=5 * k)), "open": 1, "high": 1, "low": 1, "close": 1,
                 "volume": volume} for k in slots]
    return out


async def events(session):
    session.expire_all()
    return (await session.execute(select(EntrySignalEvent).order_by(EntrySignalEvent.id))).scalars().all()


def by_key(rows):
    return {(r.symbol, r.variant): r for r in rows}


@pytest.mark.asyncio
async def test_each_symbol_and_variant_is_logged_once_and_a_repeat_logs_nothing(db):
    # Push bar 1,500 against 500 earlier today (3.0) and 3,000 usual for its slot (0.5).
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session(push=0.05, push_volume=100)},
                            chain=[call(7, 0.55, 2.99, 3.01)],
                            five_minute={"IWM": prior_sessions(3000), "SPY": prior_sessions(3000)})
    clock = {"now": NOW}
    monitor = SignalMonitor(provider, now=lambda: clock["now"])
    result = await monitor.run(db)
    assert result.logged == 4 and result.history_error is None

    rows = by_key(await events(db))
    live, shadow = rows[("IWM", "live")], rows[("IWM", "slot20")]
    assert (live.status, live.direction, live.prev_status, live.user_id) == ("signal", "call", None, USER)
    assert (live.volume_ratio, live.volume_ratio_today, live.volume_ratio_slot) == (3.0, 3.0, 0.5)
    assert live.option_symbol == "IWM   261201C00100000" and live.session_date == date(2026, 11, 24)
    assert live.evaluated_at == NOW.replace(tzinfo=None) and '"volume_baseline": "today"' in live.rules_json
    assert (shadow.status, shadow.gate_volume, shadow.volume_ratio, shadow.option_symbol) == ("watch", False, 0.5, None)
    assert '"volume_baseline": "slot"' in shadow.rules_json and '"volume_slot_sessions": 20' in shadow.rules_json
    assert rows[("SPY", "live")].status == "watch" and rows[("SPY", "slot20")].status == "watch"
    # The live row get_signals serves is the as-built one.
    assert (await rows_by_symbol(db))["IWM"].status == "signal"

    clock["now"] = NOW + timedelta(minutes=1)
    assert (await monitor.run(db)).logged == 0
    assert len(await events(db)) == 4
    assert sum(1 for c in provider.bar_calls if c[1] == "5m") == 2          # once per symbol per day


@pytest.mark.asyncio
async def test_a_change_is_logged_with_the_status_before_it(db):
    quiet = {"IWM": pushing_session(push=0.05, push_volume=100), "SPY": pushing_session(push=0.05, push_volume=100)}
    provider = FakeProvider(quiet, chain=[call(7, 0.55, 2.99, 3.01)])
    clock = {"now": NOW}
    monitor = SignalMonitor(provider, now=lambda: clock["now"])
    await monitor.run(db)
    provider.minute_bars["IWM"] = pushing_session()
    clock["now"] = NOW + timedelta(minutes=1)
    result = await monitor.run(db)

    changed = [e for e in await events(db) if e.prev_status is not None]
    assert result.logged == 1 and len(changed) == 1                      # no 5m bars: the shadow stays on watch
    assert (changed[0].symbol, changed[0].variant, changed[0].prev_status, changed[0].status) == ("IWM", "live", "watch", "signal")
    assert changed[0].prev_direction == "call" and changed[0].evaluated_at == clock["now"].replace(tzinfo=None)


@pytest.mark.asyncio
async def test_the_shadow_reads_a_chain_only_when_it_alone_passes(db):
    # IWM: 500 against 500 earlier today (1.0) but twice its usual 250 (2.0). SPY: both pass, one chain read.
    provider = FakeProvider({"IWM": pushing_session(push_volume=100), "SPY": pushing_session()},
                            chain=[call(7, 0.55, 2.99, 3.01)],
                            five_minute={"IWM": prior_sessions(250), "SPY": prior_sessions(500)})
    await SignalMonitor(provider, now=lambda: NOW).run(db)
    rows = by_key(await events(db))
    assert rows[("IWM", "live")].status == "watch" and rows[("IWM", "slot20")].status == "signal"
    assert rows[("IWM", "slot20")].volume_ratio == 2.0 and rows[("IWM", "slot20")].dte == 7
    assert rows[("SPY", "live")].status == "signal" and rows[("SPY", "slot20")].status == "signal"
    assert sorted(provider.chain_calls) == [("IWM", 2, 14, "call"), ("SPY", 2, 14, "call")]
    assert (await rows_by_symbol(db))["IWM"].status == "watch"            # the shadow never reaches entry_signals


@pytest.mark.asyncio
async def test_a_new_session_logs_again_and_a_restart_does_not(db):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session()}, chain=[call(7, 0.55, 2.99, 3.01)])
    await SignalMonitor(provider, now=lambda: NOW).run(db)
    restarted = await SignalMonitor(provider, now=lambda: NOW + timedelta(minutes=2)).run(db)
    assert restarted.logged == 0                                          # reloaded this session's last rows

    tomorrow = NOW + timedelta(days=1)
    result = await SignalMonitor(provider, now=lambda: tomorrow).run(db)
    fresh = [e for e in await events(db) if e.session_date == date(2026, 11, 25)]
    assert result.logged == 4 and len(fresh) == 4 and all(e.prev_status is None for e in fresh)
    assert all(e.status == "no_data" for e in fresh)                      # yesterday's bars are not today's


@pytest.mark.asyncio
async def test_a_failed_history_write_never_stops_the_live_rows(db):
    async with _engine.begin() as conn:
        await conn.execute(text("DROP TABLE entry_signal_events"))
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session()}, chain=[call(7, 0.55, 2.99, 3.01)])
    result = await SignalMonitor(provider, now=lambda: NOW).run(db)
    assert result.status == "ok" and result.signals == 2 and result.logged == 0
    assert "entry_signal_events" in result.history_error
    assert {r.status for r in (await rows_by_symbol(db)).values()} == {"signal"}


@pytest.mark.asyncio
async def test_switches_and_a_failed_baseline_read(db, monkeypatch):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session()}, chain=[call(7, 0.55, 2.99, 3.01)],
                            five_minute={"IWM": RuntimeError("503"), "SPY": RuntimeError("503")})
    clock = {"now": NOW}
    monitor = SignalMonitor(provider, now=lambda: clock["now"])
    await monitor.run(db)
    rows = by_key(await events(db))
    assert rows[("IWM", "live")].status == "signal"                       # the live side never needs the baseline
    shadow = rows[("IWM", "slot20")]
    assert shadow.status == "watch" and shadow.gate_volume is None and shadow.message.endswith("not read")
    clock["now"] = NOW + timedelta(minutes=5)
    await monitor.run(db)
    assert sum(1 for c in provider.bar_calls if c[1] == "5m") == 2        # not again within 15 minutes
    clock["now"] = NOW + timedelta(minutes=16)
    await monitor.run(db)
    assert sum(1 for c in provider.bar_calls if c[1] == "5m") == 4

    monkeypatch.setattr(settings, "signal_monitor_shadow_enabled", False)
    quiet = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session()}, chain=[call(7, 0.55, 2.99, 3.01)])
    await SignalMonitor(quiet, now=lambda: NOW + timedelta(days=1)).run(db)
    assert {e.variant for e in await events(db) if e.session_date == date(2026, 11, 25)} == {"live"}
    assert not [c for c in quiet.bar_calls if c[1] == "5m"]

    monkeypatch.setattr(settings, "signal_monitor_history_enabled", False)
    before = len(await events(db))
    assert (await SignalMonitor(quiet, now=lambda: NOW + timedelta(days=2)).run(db)).logged == 0
    assert len(await events(db)) == before


@pytest.mark.asyncio
async def test_get_signal_history_serves_only_the_callers_rows(db, monkeypatch):
    provider = FakeProvider({"IWM": pushing_session(), "SPY": pushing_session(push=0.05, push_volume=100)},
                            chain=[call(7, 0.55, 2.99, 3.01)],
                            five_minute={"IWM": prior_sessions(3000), "SPY": prior_sessions(3000)})
    await SignalMonitor(provider, now=lambda: NOW).run(db)
    provider.minute_bars["SPY"] = pushing_session()
    await SignalMonitor(provider, now=lambda: NOW + timedelta(minutes=2)).run(db)
    db.add(User(id=OTHER, username="b", email="b@example.com", role="user", is_active=True))
    db.add(EntrySignalEvent(user_id=OTHER, symbol="TSLA", variant="live", session_date=date(2026, 11, 24),
                            evaluated_at=NOW.replace(tzinfo=None), status="signal"))
    await db.commit()

    @asynccontextmanager
    async def session():
        async with _sessions() as s:
            yield s

    async def no_obs(*args, **kwargs):
        return None

    monkeypatch.setattr(mcp_routes, "async_session", session)
    monkeypatch.setattr(mcp_routes, "mcp_tool_observability", no_obs)
    monkeypatch.setattr(mcp_routes, "_get_mcp_user_id", lambda: USER)

    out = await mcp_routes.get_signal_history()
    assert out["source"] == "entry_signal_events" and out["truncated"] is False
    assert "TSLA" not in {r["symbol"] for r in out["rows"]}
    assert [r["evaluated_at"][:19] for r in out["rows"]] == sorted(r["evaluated_at"][:19] for r in out["rows"])
    first = out["rows"][0]
    assert list(first) == out["columns"]
    assert first["evaluated_at"].startswith("2026-11-24T09:10:10") and first["session_date"] == "2026-11-24"
    assert first["push_bar_at"].startswith("2026-11-24T09:05:00")                  # Central display zone
    assert first["rules"]["volume_baseline"] in ("today", "slot") and first["rules"]["push_min_pct_atr"] == 10.0

    spy = await mcp_routes.get_signal_history(symbols="spy", variant="live")
    assert [(r["prev_status"], r["status"]) for r in spy["rows"]] == [(None, "watch"), ("watch", "signal")]
    signals = await mcp_routes.get_signal_history(status="signal", variant="slot20")
    assert signals["rows"] == []                                                    # 0.5 of the usual slot
    assert (await mcp_routes.get_signal_history(start_date="2026-11-25"))["count"] == 0
    capped = await mcp_routes.get_signal_history(limit=2)
    assert capped["count"] == 2 and capped["truncated"] is True

    assert (await mcp_routes.get_signal_history(start_date="11/24/2026"))["error_code"] == "BAD_DATE"
    assert (await mcp_routes.get_signal_history(variant="week"))["error_code"] == "BAD_VARIANT"
    monkeypatch.setattr(mcp_routes, "_get_mcp_user_id", lambda: None)
    assert (await mcp_routes.get_signal_history())["error_code"] == "UNAUTHENTICATED"
