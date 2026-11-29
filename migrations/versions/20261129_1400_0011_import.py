"""import: CSV import batches and their rows (week 10, spec Part 4)

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-29 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_batches",
        sa.Column("admin_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="preview", nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'preview') = (resolved_at IS NULL)",
            name=op.f("ck_import_batches_resolved_at"),
        ),
        sa.CheckConstraint(
            "status IN ('preview', 'confirmed', 'discarded')",
            name=op.f("ck_import_batches_status"),
        ),
        sa.ForeignKeyConstraint(
            ["admin_id"], ["users.id"], name=op.f("fk_import_batches_admin_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_batches")),
    )
    op.create_index(op.f("ix_import_batches_admin_id"), "import_batches", ["admin_id"])
    op.create_table(
        "import_rows",
        sa.Column("batch_id", sa.BigInteger(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("error_code", sa.String(length=20), nullable=True),
        sa.Column("master_id", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.CheckConstraint(
            "(status = 'ok') = (error_code IS NULL)", name=op.f("ck_import_rows_error_code")
        ),
        sa.CheckConstraint(
            "master_id IS NULL OR status = 'ok'", name=op.f("ck_import_rows_master_only_when_ok")
        ),
        sa.CheckConstraint(
            "status <> 'blocked' OR data IS NULL", name=op.f("ck_import_rows_blocked_has_no_data")
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'error', 'blocked', 'duplicate')", name=op.f("ck_import_rows_status")
        ),
        sa.CheckConstraint("line_no >= 2", name=op.f("ck_import_rows_line_no")),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["import_batches.id"],
            name=op.f("fk_import_rows_batch_id_import_batches"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["master_id"],
            ["master_profiles.id"],
            name=op.f("fk_import_rows_master_id_master_profiles"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_rows")),
        sa.UniqueConstraint("batch_id", "line_no", name=op.f("uq_import_rows_batch_id_line_no")),
    )
    op.create_index(op.f("ix_import_rows_master_id"), "import_rows", ["master_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_import_rows_master_id"), table_name="import_rows")
    op.drop_table("import_rows")
    op.drop_index(op.f("ix_import_batches_admin_id"), table_name="import_batches")
    op.drop_table("import_batches")
