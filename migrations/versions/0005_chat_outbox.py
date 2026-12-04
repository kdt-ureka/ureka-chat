"""Persist SQS delivery state and delivery metrics."""

from alembic import op

revision = "0005_chat_outbox"
down_revision = "0004_rating_eligibility"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE chat.chat_outbox (
            chat_request_id UUID PRIMARY KEY REFERENCES chat.chat_requests ON DELETE CASCADE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            attempts INTEGER NOT NULL DEFAULT 0,
            expired_at TIMESTAMPTZ
        );
        CREATE INDEX chat_outbox_due ON chat.chat_outbox(next_attempt_at) WHERE expired_at IS NULL;
        CREATE TABLE chat.sqs_metrics (
            singleton BOOLEAN PRIMARY KEY CHECK (singleton),
            publish_failures BIGINT NOT NULL DEFAULT 0,
            redeliveries BIGINT NOT NULL DEFAULT 0,
            queue_wait_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
            received BIGINT NOT NULL DEFAULT 0
        );
        INSERT INTO chat.sqs_metrics (singleton) VALUES (true);
    """)


def downgrade() -> None:
    op.drop_table("sqs_metrics", schema="chat")
    op.drop_table("chat_outbox", schema="chat")
