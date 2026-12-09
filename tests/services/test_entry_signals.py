"""Entry signal rules: the day's move, VWAP, 15-minute trend, 5-minute push, volume, room, contract pick."""

from datetime import datetime, timedelta, timezone

from app.services.entry_signals import (
    EntryRules, day_direction, evaluate_underlying, pick_contract, session_vwap, spread_pct, trend_15m,
)

UTC = timezone.utc
OPEN = datetime(2026, 11, 24, 14, 30, tzinfo=UTC)   # 09:30 New York
ATR = 4.0
PREV_CLOSE = 99.0      # the sessions below open at 100.00: an up day once they have drifted
DOWN_CLOSE = 101.0     # the same open seen from above: a down day


def minute(i, open_, close, volume=100):
    return {"datetime": int((OPEN + timedelta(minutes=i)).timestamp() * 1000), "open": open_,
            "high": max(open_, close) + 0.01, "low": min(open_, close) - 0.01, "close": close, "volume": volume}


def session(push=0.5, push_volume=300, drift=0.01, minutes=40):
    """A slow drift from 100.00, then the 10:05 to 10:10 five-minute bar moves `push` on `push_volume` a minute."""
    bars, price = [], 100.0
    for i in range(minutes - 5):
        bars.append(minute(i, price, price + drift))
        price += drift
    for i in range(minutes - 5, minutes):
        bars.append(minute(i, price, price + push / 5, push_volume))
        price += push / 5
    return bars


NOW = OPEN + timedelta(minutes=40, seconds=10)   # 10:10:10, the push bar has just completed


def test_vwap_weights_by_volume():
    bars = [minute(0, 10, 10, 100), minute(1, 20, 20, 300)]
    assert round(session_vwap(bars), 4) == 17.5
    assert session_vwap([minute(0, 10, 10, 0)]) is None


def test_trend_needs_two_bars_and_agreement():
    up = {"open": 1, "close": 2}
    assert trend_15m([up]) is None
    assert trend_15m([{"open": 1, "close": 1.5}, up]) == "up"
    assert trend_15m([{"open": 3, "close": 2.5}, {"open": 2.4, "close": 2.0}]) == "down"
    assert trend_15m([{"open": 3, "close": 2.5}, up]) == "flat"      # closed up but under the prior close


def test_ready_call_when_every_gate_passes():
    out = evaluate_underlying(session(), ATR, PREV_CLOSE, NOW)
    assert out["status"] == "ready" and out["direction"] == "call"
    assert out["push"] == 0.5 and out["push_pct_atr"] == 12.5 and out["push_strong"] is False
    assert out["volume_ratio"] == 3.0
    assert out["push_bar_utc"] == OPEN + timedelta(minutes=35)
    assert out["price"] > out["vwap"] and out["trend_15m"] == "up"
    assert abs(out["atr_used_pct"] - 46.25) < 0.06 and out["day_dir"] == "up"       # up 1.85 on a 4.00 ATR
    gates = ("gate_day", "gate_trend", "gate_push", "gate_volume", "gate_room")
    assert [out[g] for g in gates] == [True] * 5


def test_ready_put_on_a_down_session():
    out = evaluate_underlying(session(push=-0.7, drift=-0.01), ATR, DOWN_CLOSE, NOW)
    assert out["status"] == "ready" and out["direction"] == "put" and out["day_dir"] == "down"
    assert out["push_strong"] is True and out["trend_15m"] == "down"


def test_day_direction_sets_at_the_floor_and_holds_to_the_hold_band():
    def after(*moves):   # moves in percent of a 4.00 ATR from a 100.00 prior close
        return day_direction([100.0 + m * 0.04 for m in moves], 100.0, 4.0)
    assert after(20) is None
    assert after(20, 34) == "up"
    assert after(34, 28) == "up"                 # under the floor, inside the hold band
    assert after(34, 24) is None                 # out of the hold band
    assert after(34, 24, 28) is None             # and not set again until the floor
    assert after(-34, -26) == "down"
    assert after(-34, -24) is None
    assert after(34, -34) == "down"
    assert day_direction([], 100.0, 4.0) is None


def test_a_flat_day_is_idle_whatever_the_trend_and_the_push_say():
    out = evaluate_underlying(session(), ATR, 100.0, NOW)                  # up 0.85 on a 4.00 ATR: 21%
    assert out["status"] == "idle" and out["day_dir"] is None and out["direction"] == "call"
    assert out["gate_day"] is False and out["gate_trend"] is True and out["gate_push"] is True
    assert out["gate_room"] is True                                        # nothing spent in a direction that is not set
    assert out["message"].startswith("flat: day's move 21.") and out["message"].endswith("% of D ATR, floor 33%")


def test_an_entry_against_the_day_is_idle():
    out = evaluate_underlying(session(), ATR, 103.0, NOW)                  # rallying, but down 2.15 on the day
    assert out["day_dir"] == "down" and out["direction"] == "call"
    assert out["gate_day"] is False and out["gate_trend"] is True and out["gate_room"] is True
    assert out["status"] == "idle" and out["message"] == "call is against the down day"


def test_the_day_range_reaches_the_prior_close_and_room_is_per_side():
    out = evaluate_underlying(session(), ATR, PREV_CLOSE, NOW)             # low 99.00 (prior close), high 100.86
    assert out["range_used_pct"] == 46.5
    assert abs(out["call_room_pct"] - 53.75) < 0.06                        # 100 - (100.85 - 99.00) / 4.00
    assert abs(out["put_room_pct"] - 99.75) < 0.06                         # 100 - (100.86 - 100.85) / 4.00


def test_watch_when_trend_and_room_pass_without_a_push():
    out = evaluate_underlying(session(push=0.1, push_volume=100), ATR, PREV_CLOSE, NOW)
    assert out["status"] == "watch" and out["direction"] == "call"
    assert out["gate_push"] is False and out["gate_trend"] is True


def test_push_without_volume_is_not_ready():
    out = evaluate_underlying(session(push_volume=120), ATR, PREV_CLOSE, NOW)
    assert out["gate_push"] is True and out["gate_volume"] is False and out["status"] == "watch"


def test_push_against_the_trend_fails_the_trend_gate():
    out = evaluate_underlying(session(push=-0.5), ATR, PREV_CLOSE, NOW)   # up drift, down push
    assert out["direction"] == "put" and out["gate_push"] is True
    assert out["gate_trend"] is False and out["status"] == "idle"


def test_no_limit_on_the_days_move_short_of_the_room_gate():
    out = evaluate_underlying(session(), ATR, 97.65, NOW)                  # up 3.20 on a 4.00 ATR: 80%
    assert out["atr_used_pct"] == 80.0 and out["gate_room"] is True and out["status"] == "ready"


def test_no_room_once_the_days_side_has_travelled_the_limit():
    out = evaluate_underlying(session(), ATR, 96.4, NOW)                   # 4.45 up from the low: 111% of the ATR
    assert out["day_dir"] == "up" and out["gate_room"] is False and out["status"] == "idle"
    assert out["call_room_pct"] < -10 and out["message"].startswith("ATR spent: 111% of D ATR travelled on the up side")
    loose = evaluate_underlying(session(), ATR, 96.4, NOW, EntryRules(room_used_max_pct=120))
    assert loose["gate_room"] is True and loose["status"] == "ready"


def test_the_forming_five_minute_bar_is_not_the_push_bar():
    out = evaluate_underlying(session(), ATR, PREV_CLOSE, OPEN + timedelta(minutes=39, seconds=10))
    assert out["push_bar_utc"] == OPEN + timedelta(minutes=30)
    assert out["gate_push"] is False


def test_no_data_cases():
    assert evaluate_underlying([], ATR, PREV_CLOSE, NOW)["status"] == "no_data"
    assert evaluate_underlying(session(), None, PREV_CLOSE, NOW)["message"] == "no daily ATR"
    early = evaluate_underlying(session(minutes=20), ATR, PREV_CLOSE, OPEN + timedelta(minutes=20, seconds=10))
    assert early["status"] == "no_data" and early["message"] == "waiting for two completed 15-minute bars"


def contract(dte, delta, bid, ask, option_type="call", strike=100):
    return {"symbol": f"X{dte}{option_type[0]}{strike}", "expiration": "2026-12-01", "dte": dte, "strike": strike,
            "option_type": option_type, "bid": bid, "ask": ask, "mid": (bid + ask) / 2, "delta": delta}


def test_spread_pct():
    assert round(spread_pct({"bid": 1.98, "ask": 2.02}), 2) == 2.0
    assert spread_pct({"bid": 0, "ask": 2.0}) is None


def test_pick_prefers_the_preferred_dte_band_then_delta():
    chain = [
        contract(3, 0.55, 1.99, 2.01),            # fits, outside the preferred band
        contract(7, 0.62, 2.99, 3.01),            # preferred band, delta further from 0.55
        contract(8, 0.56, 3.49, 3.51),            # preferred band, delta nearest
        contract(7, 0.55, 2.00, 2.30),            # spread too wide
        contract(7, -0.55, 2.99, 3.01, "put"),    # wrong side
        contract(20, 0.55, 4.99, 5.01),           # too far out
    ]
    picked, why = pick_contract(chain, "call")
    assert why == "" and picked["dte"] == 8 and picked["spread_pct"] == 0.57
    put, _ = pick_contract(chain, "put")
    assert put["option_type"] == "put"


def test_pick_says_why_nothing_fits():
    assert pick_contract([contract(20, 0.55, 1.99, 2.01)], "call")[1] == "no call between 2 and 14 DTE"
    assert pick_contract([contract(7, 0.30, 1.99, 2.01)], "call")[1] == "no call with delta 0.45 to 0.65"
    assert pick_contract([contract(7, 0.55, 2.00, 2.30)], "call")[1] == "no call with a spread within 3% of the mid"
    assert pick_contract([contract(7, 0.55, 2.00, 2.30)], "call", EntryRules(spread_max_pct=20))[0] is not None
