"""Shared daily guest recommendation budget and live paid-call controls."""

from alembic import op

revision = "0003_guest_budget"
down_revision = "0002_llm_metrics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE chat.guest_genre_budget (
            usage_date DATE PRIMARY KEY,
            used_count BIGINT NOT NULL CHECK (used_count >= 0)
        );
        CREATE TABLE chat.paid_call_control (
            singleton BOOLEAN PRIMARY KEY CHECK (singleton),
            paused BOOLEAN NOT NULL
        );
        INSERT INTO chat.paid_call_control VALUES (true, false);
        CREATE TABLE chat.paid_call_rejections (
            reason TEXT PRIMARY KEY CHECK (reason IN ('personal_limit','guest_limit','paused','store_unavailable')),
            total BIGINT NOT NULL CHECK (total > 0)
        );
    """)


def downgrade() -> None:
    op.drop_table("paid_call_rejections", schema="chat")
    op.drop_table("paid_call_control", schema="chat")
    op.drop_table("guest_genre_budget", schema="chat")
