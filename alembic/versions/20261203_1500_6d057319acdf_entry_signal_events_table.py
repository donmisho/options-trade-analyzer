"""Entry signal events table (signal history, OTA-862)

One additive table, entry_signal_events: every status change of the entry signal
monitor, appended and never rewritten, for the live gates and for the shadow
variant that judges volume against the same 5-minute slot over the prior 20
sessions. Read by the get_signal_history MCP tool. entry_signals is untouched.

Expand-only (deployment-workflow.md § Database migration discipline): no ALTER or
DROP on any existing table. Carries user_id (Data Isolation Invariant). Types are
portable so the same migration runs on Azure SQL and on the SQLite dev database.

Revision ID: 6d057319acdf
Revises: c4d8e2f6a9b3
Create Date: 2026-12-03 15:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "6d057319acdf"
down_revision: Union[str, Sequence[str], None] = "c4d8e2f6a9b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "entry_signal_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("symbol", sa.String(20), nullable=False),
        sa.Column("variant", sa.String(10), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("evaluated_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("direction", sa.String(4), nullable=True),
        sa.Column("prev_status", sa.String(20), nullable=True),
        sa.Column("prev_direction", sa.String(4), nullable=True),
        sa.Column("message", sa.String(400), nullable=True),
        sa.Column("last_bar_at", sa.DateTime(), nullable=True),
        sa.Column("push_bar_at", sa.DateTime(), nullable=True),
        sa.Column("price", sa.Float(), nullable=True),
        sa.Column("vwap", sa.Float(), nullable=True),
        sa.Column("trend_15m", sa.String(5), nullable=True),
        sa.Column("push", sa.Float(), nullable=True),
        sa.Column("push_pct_atr", sa.Float(), nullable=True),
        sa.Column("push_strong", sa.Boolean(), nullable=True),
        sa.Column("volume_ratio", sa.Float(), nullable=True),
        sa.Column("volume_ratio_today", sa.Float(), nullable=True),
        sa.Column("volume_ratio_slot", sa.Float(), nullable=True),
        sa.Column("atr", sa.Float(), nullable=True),
        sa.Column("prev_close", sa.Float(), nullable=True),
        sa.Column("net_change", sa.Float(), nullable=True),
        sa.Column("atr_used_pct", sa.Float(), nullable=True),
        sa.Column("range_used_pct", sa.Float(), nullable=True),
        sa.Column("gate_trend", sa.Boolean(), nullable=True),
        sa.Column("gate_push", sa.Boolean(), nullable=True),
        sa.Column("gate_volume", sa.Boolean(), nullable=True),
        sa.Column("gate_room", sa.Boolean(), nullable=True),
        sa.Column("gate_contract", sa.Boolean(), nullable=True),
        sa.Column("option_symbol", sa.String(30), nullable=True),
        sa.Column("put_call", sa.String(4), nullable=True),
        sa.Column("expiration", sa.String(10), nullable=True),
        sa.Column("dte", sa.Integer(), nullable=True),
        sa.Column("strike", sa.Float(), nullable=True),
        sa.Column("delta", sa.Float(), nullable=True),
        sa.Column("option_bid", sa.Float(), nullable=True),
        sa.Column("option_ask", sa.Float(), nullable=True),
        sa.Column("option_mid", sa.Float(), nullable=True),
        sa.Column("spread_pct", sa.Float(), nullable=True),
        sa.Column("rules_json", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_entry_signal_events_user_session", "entry_signal_events", ["user_id", "session_date"])
    op.create_index("ix_entry_signal_events_user_symbol_time", "entry_signal_events",
                    ["user_id", "symbol", "evaluated_at"])


def downgrade() -> None:
    op.drop_index("ix_entry_signal_events_user_symbol_time", table_name="entry_signal_events")
    op.drop_index("ix_entry_signal_events_user_session", table_name="entry_signal_events")
    op.drop_table("entry_signal_events")
