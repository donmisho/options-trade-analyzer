"""Entry signals: the day's direction and the room on each side

Four additive, nullable columns on entry_signals for the rules the signal monitor
gained with the day's-move floor and the directional room gate: day_dir (up, down
or null on a flat day), call_room_pct and put_room_pct (room left on each side as a
percent of the daily ATR) and gate_day (the entry is on the side of a day's move
that cleared the floor).

Expand-only (deployment-workflow.md § Database migration discipline): new nullable
columns only, nothing dropped or retyped, so code that does not know them keeps
writing its rows. Types are portable so the same migration runs on Azure SQL and on
the SQLite dev database.

Revision ID: d5e9f3a7b1c4
Revises: c4d8e2f6a9b3
Create Date: 2026-12-09 15:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d5e9f3a7b1c4"
down_revision: Union[str, Sequence[str], None] = "c4d8e2f6a9b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("entry_signals", sa.Column("day_dir", sa.String(4), nullable=True))
    op.add_column("entry_signals", sa.Column("call_room_pct", sa.Float(), nullable=True))
    op.add_column("entry_signals", sa.Column("put_room_pct", sa.Float(), nullable=True))
    op.add_column("entry_signals", sa.Column("gate_day", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("entry_signals", "gate_day")
    op.drop_column("entry_signals", "put_room_pct")
    op.drop_column("entry_signals", "call_room_pct")
    op.drop_column("entry_signals", "day_dir")
