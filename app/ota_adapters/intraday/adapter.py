"""
INTRADAY input adapter — turns a signal monitor row and an option chain into
engine candidates, and reads the engine's answer back into the four checks the
dashboard shows. Pure: no I/O.

The rules, thresholds, weights and verdict bands are rows in the engine_* tables
(seeded by alembic/versions/*_intraday_trade_candidates.py). This module only
says what each named value means. The named values:

    market_open     the regular session is open
    spread_pct      bid-ask width of the contract, percent of the mid
    day_side        'up' or 'down' from a current monitor row; None when flat,
                    not watched or not current
    contract_found  a contract was read on the side of the day's net change
    trend_with_day  the monitor's day and trend gates both pass, row current
    minutes_central minutes after midnight, America/Chicago

New algorithms over these values are configuration only: another engine_strategies
row on the INTRADAY surface with its own junction rows.
"""

from datetime import datetime, time, timezone
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from app.insight_engine import Candidate
from app.services.entry_signals import spread_pct
from app.services.price_bars import session_close

SURFACE = "INTRADAY"
DEFAULT_STRATEGY = "intraday_day_move"
CANDIDATE_TYPE = "intraday_option"
# A spread that cannot be read does not block; it just does not count as passing.
NULL_SEMANTICS = {"spread_pct": "SKIP"}
SIZING_LOOKUP = "intraday_sizing"
# A monitor row older than this was not rewritten by the last two runs.
ROW_FRESH_SECONDS = 150

_NEW_YORK = ZoneInfo("America/New_York")
_CENTRAL = ZoneInfo("America/Chicago")
_OPEN = time(9, 30)


def market_open(now: datetime, early_closes: frozenset = frozenset()) -> bool:
    local = now.astimezone(_NEW_YORK)
    if local.weekday() >= 5:
        return False
    clock = local.time().replace(tzinfo=None)
    return _OPEN <= clock < session_close(local.date(), early_closes)


def minutes_central(now: datetime) -> int:
    local = now.astimezone(_CENTRAL)
    return local.hour * 60 + local.minute


def row_is_current(row: Any, now: datetime) -> bool:
    if row is None or row.evaluated_at is None:
        return False
    at = row.evaluated_at if row.evaluated_at.tzinfo else row.evaluated_at.replace(tzinfo=timezone.utc)
    return (now - at).total_seconds() < ROW_FRESH_SECONDS


def side_of(net_change: Optional[float]) -> Optional[str]:
    if net_change is None:
        return None
    return "put" if net_change < 0 else "call"


def nearest_money(contracts: Iterable[dict], side: str, underlying: float,
                  dte_min: int, dte_max: int) -> Optional[dict]:
    """The strike nearest the money on `side`, at the nearest expiry in the DTE range."""
    fits = [
        c for c in contracts
        if c.get("option_type") == side and c.get("dte") is not None and dte_min <= c["dte"] <= dte_max
        and c.get("strike") is not None and c.get("bid") is not None and (c.get("ask") or 0) > 0
    ]
    if not fits:
        return None
    return min(fits, key=lambda c: (c["dte"], abs(c["strike"] - underlying)))


def sizing(config: Any) -> dict[str, float]:
    """stop_fraction, risk_dollars and round_trip_fee from engine_lookups."""
    return {e.lookup_key: float(e.payload["value"]) for e in config.lookups.get(SIZING_LOOKUP, [])}


def priced(contract: Optional[dict], sizes: dict[str, float]) -> dict:
    """The row's contract fields, with the stop and size that keep planned risk in bounds."""
    keys = ("option_symbol", "put_call", "expiration", "dte", "strike", "delta", "bid", "ask", "mid",
            "spread_pct", "all_in_pct", "stop_price", "risk", "max_qty")
    out: dict = dict.fromkeys(keys)
    if contract is None:
        return out
    bid, ask = contract["bid"], contract["ask"]
    mid = (bid + ask) / 2
    width = spread_pct(contract)
    out.update({
        "option_symbol": contract.get("symbol"), "put_call": contract.get("option_type"),
        "expiration": contract.get("expiration"), "dte": contract.get("dte"), "strike": contract.get("strike"),
        "delta": contract.get("delta"), "bid": bid, "ask": ask, "mid": round(mid, 2),
        # A quote with no bid is as wide as a quote can be, not unreadable.
        "spread_pct": round(width if width is not None else (ask - bid) / mid * 100, 2),
    })
    stop, risk, fee = (sizes.get(k) for k in ("stop_fraction", "risk_dollars", "round_trip_fee"))
    if fee is not None:
        out["all_in_pct"] = round(out["spread_pct"] + fee / mid, 2)
    if stop and risk:
        away = min(stop * ask, risk / 100)
        out.update({"stop_price": round(ask - away, 2), "risk": round(away * 100),
                    "max_qty": max(1, int(risk // (stop * ask * 100)))})
    return out


def build_candidate(*, symbol: str, user_id: str, strategy_key: str, row: Any, price: Optional[float],
                    net_change: Optional[float], contract: dict, now: datetime,
                    early_closes: frozenset = frozenset()) -> Candidate:
    """
    `row` is the symbol's entry_signals row or None; `contract` is priced().
    price and net_change go into the logged snapshot so outcomes can be read later.
    """
    current = row_is_current(row, now)
    return Candidate(
        candidate_id=f"{symbol}:{strategy_key}",
        candidate_type=CANDIDATE_TYPE,
        symbol=symbol,
        user_id=user_id,
        subject_type="TRADE_CANDIDATE",
        subject_id=contract.get("option_symbol"),
        named_values={
            "market_open": market_open(now, early_closes),
            "spread_pct": contract.get("spread_pct"),
            "day_side": row.day_dir if current and row.day_dir in ("up", "down") else None,
            "contract_found": contract.get("option_symbol") is not None,
            "trend_with_day": bool(current and row.gate_day is True and row.gate_trend is True),
            "minutes_central": minutes_central(now),
            # Not judged by any rule; recorded with the snapshot.
            "price": price, "net_change": net_change, "monitor_current": current,
            "watched": row is not None,
            **contract,
        },
    )


def _params(rule_set: Any, rule_key: str) -> Any:
    for b in rule_set.bindings:
        if b.rule.rule_key == rule_key:
            return next(iter(b.junction.parameters.values()), None)
    return None


def _clock(minutes: int) -> str:
    return f"{(minutes // 60 - 1) % 12 + 1}:{minutes % 60:02d}"


def describe(candidate: Candidate, record: Any, rule_set: Any) -> dict:
    """
    The four checks of one row, each a state and what was read, and why the call
    is what it is. States: g passes, w is short of it, r blocks, u no reading.
    """
    v = candidate.named_values
    checks: dict[str, tuple[str, str]] = {}

    if v["day_side"]:
        checks["day"] = ("g", f"{v['day_side'].title()} day")
    elif not v["watched"]:
        checks["day"] = ("u", "Not watched by the signal monitor")
    elif not v["monitor_current"]:
        checks["day"] = ("u", "Monitor not current")
    else:
        checks["day"] = ("u", "Flat: the day's move is under the floor")

    if not (v["watched"] and v["monitor_current"]):
        checks["trend"] = ("u", checks["day"][1])
    elif v["trend_with_day"]:
        checks["trend"] = ("g", "Trend with the day")
    else:
        checks["trend"] = ("w", "Trend is not with the day")

    start, end, now = _params(rule_set, "intraday_window_from"), _params(rule_set, "intraday_window_to"), v["minutes_central"]
    if not v["market_open"]:
        checks["window"] = ("u", "Market closed")
    elif start is None or end is None:
        checks["window"] = ("u", "No window set")
    elif start <= now <= end:
        checks["window"] = ("g", f"{_clock(start)} to {_clock(end)}")
    else:
        checks["window"] = ("w", f"Before {_clock(start)}" if now < start else f"After {_clock(end)}")

    gate, width = _params(rule_set, "intraday_cost"), v.get("spread_pct")
    if width is None:
        checks["cost"] = ("u", "No contract read")
    elif gate is None:
        checks["cost"] = ("u", f"Spread {width:.1f}%, no gate set")
    elif width <= gate:
        checks["cost"] = ("g", f"Spread {width:.1f}%, gate {gate:g}%")
    else:
        checks["cost"] = ("r", f"Spread {width:.1f}% over the {gate:g}% gate")

    halted = next((g.rule_key for g in record.gate_decisions if g.was_terminal), None)
    if halted:
        why = {"intraday_market_open": checks["window"][1], "intraday_spread_block": checks["cost"][1],
               "intraday_day_side": checks["day"][1], "intraday_contract": "No contract read"}.get(halted, halted)
    else:
        short = [text for state, text in checks.values() if state != "g"]
        why = "; ".join(short) if short else "All four checks pass"

    out: dict = {"why": why}
    for name, (state, text) in checks.items():
        out[f"check_{name}"], out[f"check_{name}_text"] = state, text
    return out
