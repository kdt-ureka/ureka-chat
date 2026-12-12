"""Store visit judgments and allow Agent requests without a user message."""

from alembic import op

revision = "0007_agent_browser"
down_revision = "0006_multi_conversations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE chat.chat_requests ALTER COLUMN user_message_id DROP NOT NULL;
        CREATE TABLE chat.agent_visits (
            actor_id uuid NOT NULL REFERENCES chat.participants(actor_id) ON DELETE CASCADE,
            visit_id uuid NOT NULL,
            reserved_on date,
            processing_until timestamptz,
            offer_id uuid UNIQUE,
            accepted_request_id uuid UNIQUE,
            expires_at timestamptz,
            keyword jsonb,
            PRIMARY KEY (actor_id, visit_id),
            CHECK ((offer_id IS NULL AND expires_at IS NULL AND keyword IS NULL)
                OR (offer_id IS NOT NULL AND expires_at IS NOT NULL AND keyword IS NOT NULL
                    AND processing_until IS NULL))
        );
        CREATE INDEX agent_visits_daily_idx ON chat.agent_visits (actor_id, reserved_on);
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE chat.chat_requests ALTER COLUMN user_message_id SET NOT NULL;
        DROP TABLE chat.agent_visits;
    """)
