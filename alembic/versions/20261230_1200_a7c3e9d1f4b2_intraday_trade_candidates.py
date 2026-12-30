"""Intraday trade candidates: the INTRADAY surface and its first strategy

Configuration rows only (engine_rules, engine_strategies,
engine_strategy_rule_junction, engine_lookups). No schema change.

INTRADAY is an optional consumer surface: a fault in these rows prunes the
surface at startup and leaves screening running. The rules are closed-set
expressions, not formulas, so the formula registry contract is untouched and the
rows load with or without the code that reads them. The engine reads config at
startup: restart the app after upgrading.

Revision ID: a7c3e9d1f4b2
Revises: d5e9f3a7b1c4
Create Date: 2026-12-30 12:00:00.000000
"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a7c3e9d1f4b2"
down_revision: Union[str, Sequence[str], None] = "d5e9f3a7b1c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


STRATEGY_KEY = "intraday_day_move"

# GO needs every scoring check; a score is the sum of the weights that pass.
STRATEGY = {
    "strategy_key": STRATEGY_KEY,
    "display_name": "Intraday day move",
    "consumer_surface": "INTRADAY",
    "description": "With the day's move: GO when day, trend, window and cost all pass.",
    "verdict_band_set": [
        {"min_score": 1.0, "max_score": 1.0, "verdict": "GO"},
        {"min_score": 0.0, "max_score": 0.9999, "verdict": "WEAK"},
    ],
    "dte_min": 1,
    "dte_max": 6,
}

# rule_key, phase, expression, named value, parameter name (None: no parameter),
# parameter type, value, evaluation order, terminal verdict, weight, intent
RULES = [
    ("intraday_market_open", "gate", "==", "market_open", "required", "boolean", True, 10, "WAIT", None,
     "The regular session is open"),
    ("intraday_spread_block", "gate", "<=", "spread_pct", "spread_max_pct", "number", 3.0, 20, "NO", None,
     "A spread over the gate blocks the trade"),
    ("intraday_day_side", "gate", "IS NOT NULL", "day_side", None, None, None, 30, "WAIT", None,
     "The day's move has a side"),
    ("intraday_contract", "gate", "==", "contract_found", "required", "boolean", True, 40, "WAIT", None,
     "A contract was read"),
    ("intraday_day", "scoring", "IS NOT NULL", "day_side", None, None, None, 10, None, 0.25,
     "Day: the move has a side"),
    ("intraday_trend", "scoring", "==", "trend_with_day", "required", "boolean", True, 20, None, 0.25,
     "Trend: the session trend agrees with the day"),
    ("intraday_window_from", "scoring", ">=", "minutes_central", "from_minute", "number", 540, 30, None, 0.125,
     "Window opens, minutes after midnight Central"),
    ("intraday_window_to", "scoring", "<=", "minutes_central", "to_minute", "number", 599, 40, None, 0.125,
     "Window closes, minutes after midnight Central"),
    ("intraday_cost", "scoring", "<=", "spread_pct", "spread_max_pct", "number", 3.0, 50, None, 0.25,
     "Cost: the spread is inside the gate"),
]

LOOKUPS = [
    ("SHARED", "consumer_surfaces", "INTRADAY", {"label": "INTRADAY"}, 4),
    ("OTA", "intraday_verdicts", "GO", {"label": "GO"}, 1),
    ("OTA", "intraday_verdicts", "WEAK", {"label": "WEAK"}, 2),
    ("OTA", "intraday_verdicts", "WAIT", {"label": "WAIT"}, 3),
    ("OTA", "intraday_verdicts", "NO", {"label": "NO"}, 4),
    ("OTA", "intraday_sizing", "stop_fraction", {"value": 0.2}, 1),
    ("OTA", "intraday_sizing", "risk_dollars", {"value": 200}, 2),
    ("OTA", "intraday_sizing", "round_trip_fee", {"value": 1.32}, 3),
]


def upgrade() -> None:
    bind = op.get_bind()
    for owner, lookup_set, key, payload, order in LOOKUPS:
        bind.execute(sa.text(
            "INSERT INTO dbo.engine_lookups (owner_app_id, lookup_set, lookup_key, payload, sort_order) "
            "VALUES (:owner, :lookup_set, :key, :payload, :sort_order)"
        ), {"owner": owner, "lookup_set": lookup_set, "key": key, "payload": json.dumps(payload), "sort_order": order})

    bind.execute(sa.text(
        "INSERT INTO dbo.engine_strategies (owner_app_id, strategy_key, display_name, consumer_surface, "
        "description, verdict_band_set, dte_min, dte_max) VALUES ('OTA', :strategy_key, :display_name, "
        ":consumer_surface, :description, :verdict_band_set, :dte_min, :dte_max)"
    ), {**STRATEGY, "verdict_band_set": json.dumps(STRATEGY["verdict_band_set"])})

    for (rule_key, phase, expression, value_name, param, param_type, value,
         order, terminal, weight, intent) in RULES:
        bind.execute(sa.text(
            "INSERT INTO dbo.engine_rules (owner_app_id, rule_key, phase, tier, intent, condition_expression, "
            "referenced_named_values, parameter_schema) VALUES ('OTA', :rule_key, :phase, 'RAW', :intent, "
            ":expression, :refs, :schema)"
        ), {"rule_key": rule_key, "phase": phase, "intent": intent, "expression": expression,
            "refs": json.dumps([value_name]),
            "schema": json.dumps({param: {"type": param_type}}) if param else None})
        bind.execute(sa.text(
            "INSERT INTO dbo.engine_strategy_rule_junction (strategy_id, rule_id, evaluation_order, "
            "stop_if_fail, weight, parameters, terminal_verdict) "
            "SELECT s.strategy_id, r.rule_id, :evaluation_order, :stop_if_fail, :weight, :parameters, "
            ":terminal_verdict FROM dbo.engine_strategies s CROSS JOIN dbo.engine_rules r "
            "WHERE s.owner_app_id = 'OTA' AND s.strategy_key = :strategy_key "
            "AND r.owner_app_id = 'OTA' AND r.rule_key = :rule_key"
        ), {"evaluation_order": order, "stop_if_fail": 1 if terminal else 0, "weight": weight,
            "parameters": json.dumps({param: value}) if param else None, "terminal_verdict": terminal,
            "strategy_key": STRATEGY_KEY, "rule_key": rule_key})


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "DELETE FROM dbo.engine_strategy_rule_junction WHERE strategy_id IN "
        "(SELECT strategy_id FROM dbo.engine_strategies WHERE owner_app_id = 'OTA' AND strategy_key = :key)"
    ), {"key": STRATEGY_KEY})
    bind.execute(sa.text(
        "DELETE FROM dbo.engine_strategies WHERE owner_app_id = 'OTA' AND strategy_key = :key"
    ), {"key": STRATEGY_KEY})
    for rule in RULES:
        bind.execute(sa.text(
            "DELETE FROM dbo.engine_rules WHERE owner_app_id = 'OTA' AND rule_key = :key"
        ), {"key": rule[0]})
    for owner, lookup_set, key, _payload, _order in LOOKUPS:
        bind.execute(sa.text(
            "DELETE FROM dbo.engine_lookups WHERE owner_app_id = :owner AND lookup_set = :lookup_set "
            "AND lookup_key = :key"
        ), {"owner": owner, "lookup_set": lookup_set, "key": key})
