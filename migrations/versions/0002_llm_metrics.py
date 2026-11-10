"""Bounded operational AI counters shared by API and worker; no user data."""

from alembic import op

revision = "0002_llm_metrics"
down_revision = "0001_chat_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE chat.llm_metrics (
            stage TEXT NOT NULL CHECK (stage IN ('interpret', 'answer', 'persona')),
            outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
            calls BIGINT NOT NULL DEFAULT 0 CHECK (calls >= 0),
            attempts BIGINT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            input_tokens BIGINT NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
            output_tokens BIGINT NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
            total_tokens BIGINT NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
            PRIMARY KEY (stage, outcome)
        )
    """)


def downgrade() -> None:
    op.drop_table("llm_metrics", schema="chat")
