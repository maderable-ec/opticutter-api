"""services that are work on the pieces, and that work on the order

Revision ID: 000000000023
Revises: 000000000022
Create Date: 2026-12-30

Additive, no data moves:

- ``additional_services``: ``creates_work`` (off for every service today, so
  each one stays the plain charge it was until an admin configures it), the
  ``code`` the seller writes on the cut list, ``charge_by`` and, for an
  assembly, how many layers it bills.
- ``order_pieces`` / ``order_placed_pieces``: ``work_text``, the piece's works
  as the shop reads them. A column and not JSON, because the additional work's
  floors count these pieces with ``IS NOT NULL``. The four code columns stay:
  every order frozen before reads them.

The downgrade drops the columns, and with them the work of the orders made
since.
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "000000000023"
down_revision: Union[str, None] = "000000000022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SERVICES = "additional_services"
_PIECES = ("order_pieces", "order_placed_pieces")


def upgrade() -> None:
    op.add_column(
        _SERVICES,
        sa.Column(
            "creates_work",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(_SERVICES, sa.Column("code", sa.String(length=8), nullable=True))
    op.add_column(
        _SERVICES,
        sa.Column(
            "charge_by",
            sa.String(length=16),
            server_default=sa.text("'manual'"),
            nullable=False,
        ),
    )
    op.add_column(_SERVICES, sa.Column("assembly_layers", sa.Integer(), nullable=True))
    op.create_unique_constraint(
        op.f("uq_additional_services_code"), _SERVICES, ["code"]
    )
    op.create_unique_constraint(
        op.f("uq_additional_services_assembly_layers"), _SERVICES, ["assembly_layers"]
    )
    op.create_check_constraint(
        op.f("ck_additional_services_charge_by_valid"),
        _SERVICES,
        "charge_by IN ('manual', 'count', 'piece', 'assembly')",
    )
    for table in _PIECES:
        op.add_column(
            table, sa.Column("work_text", sa.String(length=255), nullable=True)
        )


def downgrade() -> None:
    for table in _PIECES:
        op.drop_column(table, "work_text")
    op.drop_constraint(
        op.f("ck_additional_services_charge_by_valid"), _SERVICES, type_="check"
    )
    op.drop_constraint(
        op.f("uq_additional_services_assembly_layers"), _SERVICES, type_="unique"
    )
    op.drop_constraint(op.f("uq_additional_services_code"), _SERVICES, type_="unique")
    for column in ("assembly_layers", "charge_by", "code", "creates_work"):
        op.drop_column(_SERVICES, column)
