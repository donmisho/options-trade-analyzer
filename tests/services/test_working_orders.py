"""Working orders read path: which stored orders count as resting, their rows, scoping and the MCP tool."""

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.api.mcp_routes as mcp_routes
from app.models.database import Base, BrokerAccount, BrokerOrder, BrokerSyncRun, User
from app.providers.schwab_account import option_symbol
from app.services.broker_activity import normalize_order
from app.services.working_orders import ORDER_COLUMNS, list_working_order_rows, order_role

_engine = create_async_engine("sqlite+aiosqlite://", echo=False)
_sessions = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)

SYNCED = datetime(2026, 12, 1, 20, 0, 5)          # UTC, 14:00:05 Chicago
ENTERED = "2026-12-01T15:31:00+0000"              # 09:31 Chicago


def leg(root, exp, pc, strike, instruction, effect, qty=2):
    symbol = option_symbol(root, exp, pc, strike)
    return {"instrument": {"assetType": "OPTION", "symbol": symbol, "putCall": pc, "underlyingSymbol": root},
            "instruction": instruction, "positionEffect": effect, "quantity": qty}


def bracket(order_id=7001, entered=ENTERED, stop_status="AWAITING_STOP_CONDITION", target_status="WORKING"):
    """A filled buy of two IWM calls with its OCO: a 3.10 target and a 1.60 stop."""
    exp = date(2026, 12, 4)
    close = leg("IWM", exp, "CALL", 276.0, "SELL_TO_CLOSE", "CLOSING")
    return {
        "orderId": order_id, "orderType": "LIMIT", "orderStrategyType": "TRIGGER", "status": "FILLED", "session": "NORMAL",
        "duration": "DAY", "price": 2.04, "quantity": 2, "filledQuantity": 2, "remainingQuantity": 0, "enteredTime": entered,
        "orderLegCollection": [leg("IWM", exp, "CALL", 276.0, "BUY_TO_OPEN", "OPENING")],
        "childOrderStrategies": [{"orderStrategyType": "OCO", "childOrderStrategies": [
            {"orderId": order_id + 1, "orderType": "LIMIT", "orderStrategyType": "SINGLE", "status": target_status, "price": 3.10,
             "duration": "GOOD_TILL_CANCEL", "quantity": 2, "filledQuantity": 0, "remainingQuantity": 2, "enteredTime": entered,
             "orderLegCollection": [close]},
            {"orderId": order_id + 2, "orderType": "STOP", "orderStrategyType": "SINGLE", "status": stop_status, "stopPrice": 1.60,
             "stopType": "MARK", "duration": "GOOD_TILL_CANCEL", "quantity": 2, "filledQuantity": 0, "remainingQuantity": 2,
             "enteredTime": entered, "orderLegCollection": [close]},
        ]}],
    }


async def store(db, raw, user_id="user-don", account_id=1):
    for values in normalize_order(raw):
        db.add(BrokerOrder(user_id=user_id, account_id=account_id, provider="schwab", **values))
    await db.commit()


@pytest_asyncio.fixture(autouse=True)
async def _db_setup(monkeypatch):
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr("app.services.working_orders.settings.broker_activity_display_tz", "America/Chicago")
    async with _sessions() as db:
        db.add(User(id="user-don", username="don", email="don@example.com", role="admin", is_active=True))
        db.add(User(id="user-two", username="two", email="two@example.com", role="admin", is_active=True))
        db.add(BrokerAccount(id=1, user_id="user-don", provider="schwab", account_hash="H1", account_last4="7892", label="Options"))
        db.add(BrokerAccount(id=2, user_id="user-don", provider="schwab", account_hash="H2", account_last4="1234", label="IRA"))
        db.add(BrokerAccount(id=3, user_id="user-two", provider="schwab", account_hash="H3", account_last4="0001", label="Other"))
        db.add(BrokerSyncRun(user_id="user-don", started_at=SYNCED - timedelta(seconds=5), finished_at=SYNCED, status="ok",
                             window_start=datetime(2026, 12, 1, 15, 0), window_end=SYNCED))
        await db.commit()
    yield
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.mark.asyncio
async def test_bracket_gives_the_resting_stop_and_target_but_not_the_filled_entry():
    async with _sessions() as db:
        await store(db, bracket())
        result = await list_working_order_rows(db, "user-don")
        assert result["columns"] == ORDER_COLUMNS and result["count"] == 2 and result["source"] == "broker_orders"
        by_role = {r["role"]: r for r in result["rows"]}
        assert set(by_role) == {"stop", "target"}
        stop = by_role["stop"]
        assert set(ORDER_COLUMNS) == set(stop)
        assert stop["order_id"] == "7003" and stop["parent_order_id"] == "7001" and stop["account"] == "Options"
        assert stop["stop_price"] == 1.6 and stop["price"] is None and stop["stop_type"] == "MARK"
        assert stop["status"] == "AWAITING_STOP_CONDITION" and stop["order_type"] == "STOP"
        assert stop["symbol"] == "IWM" and stop["put_call"] == "CALL" and stop["strike"] == "276"
        assert stop["expiration_date"] == "2026-12-04" and stop["remaining_quantity"] == 2
        assert stop["instruction"] == "SELL_TO_CLOSE" and stop["duration"] == "GOOD_TILL_CANCEL"
        assert stop["entered_at"] == "2026-12-01 09:31:00"                     # Chicago wall clock
        assert by_role["target"]["price"] == 3.1 and by_role["target"]["stop_price"] is None
        assert result["synced_at"] == "2026-12-01 14:00:05" and result["sync_age_seconds"] > 0
        assert result["unconfirmed_older_orders"] == 0 and result["truncated"] is False


@pytest.mark.asyncio
async def test_finished_orders_are_left_out():
    async with _sessions() as db:
        await store(db, bracket(stop_status="FILLED", target_status="CANCELED"))
        assert (await list_working_order_rows(db, "user-don"))["count"] == 0


@pytest.mark.asyncio
async def test_filters_and_user_scope():
    async with _sessions() as db:
        await store(db, bracket())
        await store(db, bracket(order_id=8001), account_id=2)
        await store(db, bracket(order_id=9001), user_id="user-two", account_id=3)
        assert (await list_working_order_rows(db, "user-don"))["count"] == 4
        assert (await list_working_order_rows(db, "user-two"))["count"] == 2
        assert (await list_working_order_rows(db, "nobody"))["count"] == 0
        assert (await list_working_order_rows(db, "user-don", account="IRA"))["count"] == 2
        assert (await list_working_order_rows(db, "user-don", symbols=["SPY"]))["count"] == 0
        stops = await list_working_order_rows(db, "user-don", symbols=["IWM"], roles=["stop"])
        assert [r["order_id"] for r in stops["rows"]] == ["8003", "7003"]
        capped = await list_working_order_rows(db, "user-don", limit=1)
        assert capped["count"] == 1 and capped["truncated"] is True


@pytest.mark.asyncio
async def test_an_order_older_than_the_repoll_window_is_counted_not_returned():
    async with _sessions() as db:
        await store(db, bracket(entered="2026-11-20T15:31:00+0000"))           # eleven days before the window start
        result = await list_working_order_rows(db, "user-don")
        assert result["count"] == 0 and result["unconfirmed_older_orders"] == 2


@pytest.mark.asyncio
async def test_no_good_run_yet_gives_rows_and_no_sync_time():
    async with _sessions() as db:
        await store(db, bracket(order_id=9001), user_id="user-two", account_id=3)
        result = await list_working_order_rows(db, "user-two")
        assert result["count"] == 2 and result["synced_at"] == "" and result["sync_age_seconds"] is None


def test_roles():
    def order(order_type, effect):
        return BrokerOrder(order_type=order_type, position_effect=effect)
    assert order_role(order("STOP", "CLOSING")) == "stop"
    assert order_role(order("STOP_LIMIT", "CLOSING")) == "stop"
    assert order_role(order("TRAILING_STOP", "CLOSING")) == "stop"
    assert order_role(order("LIMIT", "CLOSING")) == "target"
    assert order_role(order("MARKET", "CLOSING")) == "other"
    assert order_role(order("LIMIT", "OPENING")) == "entry"
    assert order_role(order("LIMIT", None)) == "other"


@pytest.fixture
def mcp_db(monkeypatch):
    @asynccontextmanager
    async def session():
        async with _sessions() as db:
            yield db

    async def no_obs(*args, **kwargs):
        return None

    monkeypatch.setattr(mcp_routes, "async_session", session)
    monkeypatch.setattr(mcp_routes, "mcp_tool_observability", no_obs)


@pytest.mark.asyncio
async def test_mcp_tool_reads_for_the_token_user_and_parses_its_lists(mcp_db, monkeypatch):
    async with _sessions() as db:
        await store(db, bracket())
    monkeypatch.setattr(mcp_routes, "_get_mcp_user_id", lambda: "user-don")
    result = await mcp_routes.get_working_orders(symbols=" iwm ,spy", role="Stop")
    assert result["count"] == 1 and result["rows"][0]["stop_price"] == 1.6
    monkeypatch.setattr(mcp_routes, "_get_mcp_user_id", lambda: None)
    assert (await mcp_routes.get_working_orders())["error_code"] == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_mcp_tool_reports_a_database_failure(monkeypatch):
    @asynccontextmanager
    async def broken():
        raise RuntimeError("database is down")
        yield

    monkeypatch.setattr(mcp_routes, "async_session", broken)
    monkeypatch.setattr(mcp_routes, "_get_mcp_user_id", lambda: "user-don")
    result = await mcp_routes.get_working_orders()
    assert result["error"] is True and result["error_code"] == "DB_UNAVAILABLE" and "down" in result["message"]
