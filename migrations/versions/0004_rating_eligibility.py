"""Record watch clicks with verified recommendation provenance."""

from alembic import op

revision = "0004_rating_eligibility"
down_revision = "0003_guest_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE chat.recommendation_watch_clicks (
            actor_id UUID NOT NULL REFERENCES chat.participants(actor_id) ON DELETE CASCADE,
            content_id UUID NOT NULL,
            first_clicked_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (actor_id, content_id)
        );
        CREATE INDEX recommendation_watch_clicks_page_idx
            ON chat.recommendation_watch_clicks (actor_id, first_clicked_at DESC, content_id ASC);
    """)


def downgrade() -> None:
    op.drop_table("recommendation_watch_clicks", schema="chat")
