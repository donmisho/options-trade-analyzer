"""
Intraday trade candidates: the seeded rows, loaded as the app loads them, give
the dashboard's calls (GO, WEAK, WAIT, NO).
"""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.insight_engine import InMemoryConfigSource, load_config
from app.insight_engine.validation import validate_by_surface
from app.ota_adapters.engine_runtime import build_combined_registry
from app.ota_adapters.intraday import adapter
from app.services import trade_candidates

_MIGRATION = next((Path(__file__).parents[2] / "alembic" / "versions").glob("*_intraday_trade_candidates.py"))
_spec = importlib.util.spec_from_file_location("intraday_migration", _MIGRATION)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

# Wednesday 2026-12-30, 9:30 Central.
NOW = datetime(2026, 12, 30, 15, 30, tzinfo=timezone.utc)


def _source() -> InMemoryConfigSource:
    rules, junction = [], []
    for n, (key, phase, expr, value_name, param, ptype, value, order, terminal, weight, intent) in enumerate(migration.RULES, 1):
        rules.append({"rule_id": n, "owner_app_id": "OTA", "rule_key": key, "phase": phase, "tier": "RAW",
                      "intent": intent, "condition_expression": expr, "formula_ref": None,
                      "referenced_named_values": json.dumps([value_name]),
                      "parameter_schema": json.dumps({param: {"type": ptype}}) if param else None, "enabled": True})
        junction.append({"strategy_id": 1, "rule_id": n, "evaluation_order": order, "stop_if_fail": bool(terminal),
                         "weight": weight, "parameters": json.dumps({param: value}) if param else None,
                         "terminal_verdict": terminal, "enabled": True})
    strategy = {**migration.STRATEGY, "strategy_id": 1, "owner_app_id": "OTA", "enabled": True,
                "verdict_band_set": json.dumps(migration.STRATEGY["verdict_band_set"])}
    lookups = [{"owner_app_id": o, "lookup_set": s, "lookup_key": k, "payload": json.dumps(p), "sort_order": i}
               for o, s, k, p, i in migration.LOOKUPS]
    apps = [{"app_id": a, "status": "active", "enabled": True} for a in ("SHARED", "OTA")]
    return InMemoryConfigSource(apps=apps, rules=rules, strategies=[strategy], junction=junction, lookups=lookups)


@pytest.fixture(scope="module")
def config():
    return load_config(_source())


def _row(**over):
    fields = {"evaluated_at": (NOW - timedelta(seconds=30)).replace(tzinfo=None), "day_dir": "up",
              "gate_day": True, "gate_trend": True, "net_change": 2.0, "price": 100.0}
    return SimpleNamespace(**{**fields, **over})


def _contract(**over):
    fields = {"symbol": "ABC  270104C00100000", "option_type": "call", "expiration": "2027-01-04", "dte": 5,
              "strike": 100.0, "bid": 1.98, "ask": 2.02, "delta": 0.5}
    return {**fields, **over}


def _judge(config, now=NOW, row="default", contract="default", sink=None):
    market = [{"symbol": "ABC", "row": _row() if row == "default" else row, "price": 100.0, "net_change": 2.0,
               "contract": _contract() if contract == "default" else contract, "error": None}]
    return trade_candidates.judge(market, config=config, strategy_key=migration.STRATEGY_KEY,
                                  user_id="u1", now=now, sink=sink)[0]


def test_seeded_surface_validates(config):
    result = validate_by_surface(config, formula_registry=build_combined_registry(), source=_source())
    report = result.per_surface[adapter.SURFACE]
    assert report.is_valid, report.summary()


def test_go_when_all_four_pass(config):
    row = _judge(config)
    assert (row["call"], row["why"], row["score"]) == ("GO", "All four checks pass", 1.0)
    assert [row[f"check_{c}"] for c in ("day", "trend", "window", "cost")] == ["g"] * 4
    assert (row["stop_price"], row["risk"], row["max_qty"], row["spread_pct"], row["all_in_pct"]) == (1.62, 40, 4, 2.0, 2.66)


@pytest.mark.parametrize("minute, call", [(14, "WEAK"), (15, "GO"), (74, "GO"), (75, "WEAK")])
def test_window_edges(config, minute, call):
    # 14:45 UTC is 8:45 Central, so minute 15 is 9:00 and minute 74 is 9:59.
    now = datetime(2026, 12, 30, 14, 45, tzinfo=timezone.utc) + timedelta(minutes=minute)
    assert _judge(config, now=now, row=_row(evaluated_at=now.replace(tzinfo=None)))["call"] == call


def test_weak_without_trend(config):
    row = _judge(config, row=_row(gate_trend=False))
    assert (row["call"], row["why"], row["check_trend"]) == ("WEAK", "Trend is not with the day", "w")


def test_no_when_spread_is_over_the_gate(config):
    row = _judge(config, contract=_contract(bid=1.80, ask=2.20))
    assert (row["call"], row["check_cost"], row["why"]) == ("NO", "r", "Spread 20.0% over the 3% gate")


def test_spread_block_comes_before_a_flat_day(config):
    assert _judge(config, row=_row(day_dir=None), contract=_contract(bid=1.0, ask=2.0))["call"] == "NO"


def test_wait_when_market_closed_even_with_a_wide_spread(config):
    saturday = NOW + timedelta(days=3)
    row = _judge(config, now=saturday, contract=_contract(bid=1.0, ask=2.0))
    assert (row["call"], row["why"]) == ("WAIT", "Market closed")


@pytest.mark.parametrize("row, why", [
    (None, "Not watched by the signal monitor"),
    (_row(day_dir=None), "Flat: the day's move is under the floor"),
    (_row(evaluated_at=(NOW - timedelta(minutes=10)).replace(tzinfo=None)), "Monitor not current"),
])
def test_wait_without_a_side(config, row, why):
    out = _judge(config, row=row)
    assert (out["call"], out["why"]) == ("WAIT", why)


def test_wait_without_a_contract(config):
    row = _judge(config, contract=None)
    assert (row["call"], row["why"], row["check_cost"]) == ("WAIT", "No contract read", "u")


def test_sink_records_each_decision(config):
    class Sink:
        snapshots, decisions = [], []

        def write_snapshots(self, records):
            self.snapshots += records

        def write_decisions(self, records):
            self.decisions += records

    sink = Sink()
    _judge(config, sink=sink)
    assert [(s.symbol, s.user_id, s.verdict, s.strategy_key) for s in sink.snapshots] == [("ABC", "u1", "GO", migration.STRATEGY_KEY)]
    assert len(sink.decisions) >= 4
    json.dumps(sink.snapshots[0].payload_json, default=str)


def test_nearest_money_takes_the_first_expiry_in_range():
    chain = [_contract(dte=0, strike=100), _contract(dte=3, strike=105), _contract(dte=3, strike=101),
             _contract(dte=5, strike=100), _contract(dte=3, strike=100, option_type="put")]
    assert adapter.nearest_money(chain, "call", 100.0, 1, 6)["strike"] == 101
    assert adapter.nearest_money(chain, "call", 100.0, 7, 14) is None


class _Db:
    def __init__(self, rows):
        self._rows = rows

    async def execute(self, _query):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self._rows))


class _Provider:
    def __init__(self):
        self.chains = []

    async def get_quote(self, symbol):
        if symbol == "BAD":
            raise RuntimeError("no data")
        return {"price": 50.0, "change": -1.0}

    async def get_chain(self, **kwargs):
        self.chains.append(kwargs)
        strike = 100.0 if kwargs["option_type"] == "call" else 50.0
        return {"underlying_price": strike,
                "contracts": [_contract(option_type=kwargs["option_type"], strike=strike, dte=kwargs["min_dte"])]}


@pytest.mark.asyncio
async def test_current_candidates_for_watched_and_unwatched_names(config):
    rows = [_row(symbol="ABC", evaluated_at=datetime.now(timezone.utc).replace(tzinfo=None))]
    provider = _Provider()
    runtime = SimpleNamespace(config=config, config_version="v1", sink=None)
    out = await trade_candidates.get_trade_candidates(_Db(rows), provider, runtime, "u1",
                                                      symbols=["abc", "XYZ", "BAD"], now=datetime.now(timezone.utc))
    assert out["strategy"] == migration.STRATEGY_KEY and (out["dte_min"], out["dte_max"]) == (1, 6)
    assert [r["symbol"] for r in out["rows"]] == ["ABC", "XYZ", "BAD"]
    abc, xyz, bad = out["rows"]
    assert (abc["put_call"], xyz["put_call"]) == ("call", "put")
    assert bad["error"] == "no data" and bad["option_symbol"] is None
    assert list(abc) == trade_candidates.COLUMNS and out["auth_error"] is False


def test_unloaded_surface_is_reported():
    empty = SimpleNamespace(strategies={})
    with pytest.raises(trade_candidates.CandidatesUnavailable):
        trade_candidates.resolve_strategy(empty, None)
