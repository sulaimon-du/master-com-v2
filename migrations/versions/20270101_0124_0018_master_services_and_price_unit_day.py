"""master_services and price unit day

Revision ID: 0018
Revises: 0017
Create Date: 2027-01-01 01:24:07.330289
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


OLD_UNITS = "('fixed', 'm2', 'running_m', 'piece', 'hour')"
NEW_UNITS = "('fixed', 'm2', 'running_m', 'piece', 'hour', 'day')"
PRICES = (("requests", "budget"), ("responses", "price"))


def _units(allowed: str) -> None:
    """The prices of requests and responses use the same units as the price list."""
    for table, column in PRICES:
        name = op.f(f"ck_{table}_{column}_unit")
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"{column}_unit IN {allowed}")


def upgrade() -> None:
    _units(NEW_UNITS)
    op.create_table(
        "master_services",
        sa.Column("master_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("price_kind", sa.String(length=10), nullable=False),
        sa.Column("price_amount", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("price_unit", sa.String(length=10), nullable=True),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.CheckConstraint(
            "(price_kind IN ('from', 'exact')) = (price_amount IS NOT NULL) AND (price_kind IN ('from', 'exact')) = (price_unit IS NOT NULL)",
            name=op.f("ck_master_services_amount_with_kind"),
        ),
        sa.CheckConstraint("btrim(name) <> ''", name=op.f("ck_master_services_name_not_blank")),
        sa.CheckConstraint(
            "price_kind IN ('from', 'exact', 'negotiable', 'free')",
            name=op.f("ck_master_services_kind"),
        ),
        sa.CheckConstraint(
            "price_unit IN ('fixed', 'm2', 'running_m', 'piece', 'hour', 'day')",
            name=op.f("ck_master_services_unit"),
        ),
        sa.CheckConstraint("price_amount > 0", name=op.f("ck_master_services_amount_positive")),
        sa.ForeignKeyConstraint(
            ["master_id"],
            ["master_profiles.id"],
            name=op.f("fk_master_services_master_id_master_profiles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_master_services")),
    )
    op.create_index(
        op.f("ix_master_services_master_id"), "master_services", ["master_id"], unique=False
    )


def downgrade() -> None:
    # A price per day has no older unit. "By agreement" is true; the sum with another unit is not.
    op.execute(
        "UPDATE requests SET budget_unit = NULL, budget_amount = NULL WHERE budget_unit = 'day'"
    )
    op.execute(
        "UPDATE responses SET price_unit = NULL, price_amount = NULL WHERE price_unit = 'day'"
    )
    _units(OLD_UNITS)
    op.drop_index(op.f("ix_master_services_master_id"), table_name="master_services")
    op.drop_table("master_services")
