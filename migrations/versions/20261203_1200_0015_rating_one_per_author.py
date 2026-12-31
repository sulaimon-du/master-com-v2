"""recount ratings: only the newest visible review of each author counts (R-031)

Week 12 audit A1: one client's many completed requests with the same master weigh as one
opinion, the latest. `reviews.recompute` applies the rule from now on; this sets the numbers of
every profile once, with the same formula (R-018: C = 5, m = 4.0; average to 2 places and score
to 3, both rounded half up) and copies the score into the search rows.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        WITH counted AS (
            SELECT DISTINCT ON (master_id, author_id) master_id, rating
            FROM reviews
            WHERE hidden_at IS NULL
            ORDER BY master_id, author_id, created_at DESC, id DESC
        ),
        totals AS (
            SELECT master_id, count(*) AS n, sum(rating) AS total
            FROM counted GROUP BY master_id
        )
        UPDATE master_profiles AS m
        SET reviews_count = coalesce(t.n, 0),
            rating_avg = round(t.total::numeric / t.n, 2),
            rating_score = round((5 * 4.0 + t.total) / (5 + t.n), 3)
        FROM master_profiles AS p
        LEFT JOIN totals AS t ON t.master_id = p.id
        WHERE m.id = p.id
        """
    )
    op.execute(
        """
        UPDATE master_search AS s
        SET rating_score = m.rating_score
        FROM master_profiles AS m
        WHERE m.id = s.master_id AND s.rating_score IS DISTINCT FROM m.rating_score
        """
    )


def downgrade() -> None:
    # Data only, no schema change: the 0014 schema holds these numbers as well. The old
    # (every-review) numbers are not restored; any later review change recomputes them anyway.
    pass
