"""
Working orders read path: the broker_orders rows that are still resting at the broker,
in the rows the Short-DTE Trade Lab dashboard reads to show the stop behind each open
position. Nothing here calls Schwab: the account activity poller keeps broker_orders
current every 15 minutes in market hours, so a row is as fresh as the last poll.
Always user-scoped.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.database import BrokerAccount, BrokerOrder, BrokerSyncRun
from app.services.broker_activity import zone

# Schwab order statuses that mean the order has not finished: resting, queued, or waiting
# on its parent, a condition or a review. FILLED, CANCELED, REJECTED, EXPIRED and REPLACED
# are finished.
WORKING_STATUSES = (
    "WORKING", "AWAITING_PARENT_ORDER", "AWAITING_CONDITION", "AWAITING_STOP_CONDITION",
    "AWAITING_MANUAL_REVIEW", "AWAITING_UR_OUT", "AWAITING_RELEASE_TIME", "ACCEPTED",
    "PENDING_ACTIVATION", "PENDING_ACKNOWLEDGEMENT", "PENDING_REPLACE", "PENDING_CANCEL",
    "QUEUED", "NEW",
)
STOP_TYPES = ("STOP", "STOP_LIMIT", "TRAILING_STOP", "TRAILING_STOP_LIMIT")

# The poller re-reads orders entered up to this long before its window (ORDER_OVERLAP in
# app/agents/account_activity_sync.py). An order entered earlier is no longer re-read, so
# its stored status cannot be trusted and it is left out.
REPOLL_WINDOW = timedelta(days=7)

ORDER_COLUMNS = [
    "order_id", "parent_order_id", "account", "role", "status", "status_description", "order_type",
    "order_strategy_type", "instruction", "position_effect", "duration", "session", "symbol",
    "option_symbol", "put_call", "strike", "expiration_date", "structure", "quantity",
    "filled_quantity", "remaining_quantity", "price", "stop_price", "stop_type",
    "stop_price_link_basis", "stop_price_link_type", "stop_price_offset", "entered_at", "updated_at",
]


def _num(value) -> Optional[float]:
    return float(value) if value is not None else None


def _local(moment: Optional[datetime], tz) -> str:
    if moment is None:
        return ""
    aware = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
    return aware.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def order_role(order) -> str:
    """stop, target, entry or other, from the order type and what it does to the position."""
    effect = (order.position_effect or "").upper()
    kind = (order.order_type or "").upper()
    if effect == "CLOSING":
        if kind in STOP_TYPES:
            return "stop"
        if kind == "LIMIT":
            return "target"
    if effect == "OPENING":
        return "entry"
    return "other"


def order_row(order, account_label: str, display_tz: str = "America/Chicago") -> dict:
    """One broker_orders row as the dashboard's order row. Times are wall-clock text in display_tz."""
    tz = zone(display_tz)
    return {
        "order_id": str(order.order_id),
        "parent_order_id": str(order.parent_order_id) if order.parent_order_id is not None else "",
        "account": account_label,
        "role": order_role(order),
        "status": order.status or "",
        "status_description": order.status_description or "",
        "order_type": order.order_type or "",
        "order_strategy_type": order.order_strategy_type or "",
        "instruction": order.instruction or "",
        "position_effect": order.position_effect or "",
        "duration": order.duration or "",
        "session": order.session or "",
        "symbol": order.underlying_symbol or "",
        "option_symbol": order.option_symbol or "",
        "put_call": order.put_call or "",
        "strike": order.strikes_text or "",
        "expiration_date": order.expiration_date.isoformat() if order.expiration_date else "",
        "structure": order.structure or "",
        "quantity": _num(order.quantity),
        "filled_quantity": _num(order.filled_quantity),
        "remaining_quantity": _num(order.remaining_quantity),
        "price": _num(order.price),
        "stop_price": _num(order.stop_price),
        "stop_type": order.stop_type or "",
        "stop_price_link_basis": order.stop_price_link_basis or "",
        "stop_price_link_type": order.stop_price_link_type or "",
        "stop_price_offset": _num(order.stop_price_offset),
        "entered_at": _local(order.entered_time, tz),
        "updated_at": _local(order.updated_at, tz),
    }


async def list_working_order_rows(
    db: AsyncSession,
    user_id: str,
    symbols: Optional[list[str]] = None,
    account: Optional[str] = None,
    roles: Optional[list[str]] = None,
    limit: int = 500,
) -> dict:
    """Orders still resting at the broker for one user, newest first, as of the poller's last good run."""
    tz = zone(settings.broker_activity_display_tz)
    last = (await db.execute(
        select(BrokerSyncRun)
        .where(BrokerSyncRun.user_id == user_id, BrokerSyncRun.status == "ok")
        .order_by(BrokerSyncRun.started_at.desc()).limit(1)
    )).scalar_one_or_none()
    query = (
        select(BrokerOrder, BrokerAccount)
        .join(BrokerAccount, BrokerAccount.id == BrokerOrder.account_id)
        .where(BrokerOrder.user_id == user_id, BrokerOrder.status.in_(WORKING_STATUSES))
        .order_by(BrokerOrder.entered_time.desc(), BrokerOrder.order_id.desc())
    )
    if symbols:
        query = query.where(BrokerOrder.underlying_symbol.in_(symbols))
    if account:
        query = query.where(BrokerAccount.label == account)
    cutoff = (last.window_start - REPOLL_WINDOW) if last is not None and last.window_start is not None else None
    rows, unconfirmed = [], 0
    for order, acct in (await db.execute(query)).all():
        # Entered before the poller's order window: its status is whatever it was when last read.
        if cutoff is not None and order.entered_time is not None and order.entered_time < cutoff:
            unconfirmed += 1
            continue
        row = order_row(order, acct.label, settings.broker_activity_display_tz)
        if roles and row["role"] not in roles:
            continue
        rows.append(row)
    cap = max(1, min(int(limit or 500), 2000))
    now = datetime.now(timezone.utc)
    synced = (last.finished_at or last.started_at) if last is not None else None
    synced_aware = synced.replace(tzinfo=timezone.utc) if synced is not None and synced.tzinfo is None else synced
    return {
        "columns": ORDER_COLUMNS,
        "rows": rows[:cap],
        "count": min(len(rows), cap),
        "truncated": len(rows) > cap,
        "unconfirmed_older_orders": unconfirmed,
        "synced_at": _local(synced, tz),
        "sync_age_seconds": int((now - synced_aware).total_seconds()) if synced_aware is not None else None,
        "as_of": now.isoformat(),
        "display_tz": settings.broker_activity_display_tz,
        "source": "broker_orders",
    }
