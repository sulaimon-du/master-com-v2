"""Migration 0012 adds the claim note, the consent columns, the `claim_result` event and the
`profile_claim` audit target, and takes them away cleanly (restores head afterwards)."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI


def _columns(engine, table: str) -> set[str]:  # type: ignore[no-untyped-def]
    return {c["name"] for c in inspect(engine).get_columns(table)}


def test_claim_and_consent_columns_come_and_go(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    user_id = None
    try:
        with migrated_engine.begin() as c:
            user_id = c.execute(
                text("INSERT INTO users (email) VALUES ('mig12@example.com') RETURNING id")
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO notification_prefs (user_id, event, channel, enabled) "
                    "VALUES (:u, 'claim_result', 'email', false)"
                ),
                {"u": user_id},
            )
            c.execute(
                text(
                    "INSERT INTO admin_actions (admin_id, action, target_type, target_id) "
                    "VALUES (NULL, 'auto_approve_claim', 'profile_claim', 1)"
                )
            )
            c.execute(
                text(
                    "INSERT INTO jobs (kind, payload) VALUES ('notify', "
                    '\'{"event": "claim_result"}\'::jsonb)'
                )
            )
        command.downgrade(cfg, "0011")
        assert "resolution_note" not in _columns(migrated_engine, "profile_claims")
        assert not {"terms_accepted_at", "terms_version"} & _columns(migrated_engine, "users")
        with migrated_engine.begin() as c:
            assert not c.execute(
                text("SELECT 1 FROM notification_prefs WHERE event = 'claim_result'")
            ).first()
            assert not c.execute(
                text("SELECT 1 FROM admin_actions WHERE target_type = 'profile_claim'")
            ).first()
            assert not c.execute(
                text("SELECT 1 FROM jobs WHERE payload->>'event' = 'claim_result'")
            ).first()
        command.upgrade(cfg, "head")
        assert "resolution_note" in _columns(migrated_engine, "profile_claims")
        assert {"terms_accepted_at", "terms_version"} <= _columns(migrated_engine, "users")
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                c.execute(text("DELETE FROM notification_prefs WHERE user_id = :v"), {"v": user_id})
                c.execute(text("DELETE FROM users WHERE id = :v"), {"v": user_id})
