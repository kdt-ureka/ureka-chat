"""Allow several conversations per member and scope message replays to the conversation."""

import re
import unicodedata

import sqlalchemy as sa
from alembic import op

revision = "0005_multi_conversations"
down_revision = "0004_rating_eligibility"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TRIGGER touch_updated_at ON chat.conversations")
    op.add_column("conversations", sa.Column("title", sa.Text()), schema="chat")
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("""
        SELECT c.conversation_id, (
            SELECT content FROM chat.messages
            WHERE conversation_id = c.conversation_id AND role = 'USER'
            ORDER BY sequence_no LIMIT 1
        ) AS first_message
        FROM chat.conversations c
    """)
    )
    for row in rows:
        normalized = unicodedata.normalize("NFC", row.first_message or "")
        plain = "".join(" " if unicodedata.category(char) == "Cc" else char for char in normalized)
        title = re.sub(r"\s+", " ", plain).strip()[:30] or "새 대화"
        connection.execute(
            sa.text("UPDATE chat.conversations SET title=:title WHERE conversation_id=:id"),
            {"title": title, "id": row.conversation_id},
        )
    op.alter_column("conversations", "title", nullable=False, schema="chat")
    op.drop_constraint(
        "conversations_actor_id_persona_id_key", "conversations", type_="unique", schema="chat"
    )
    op.add_column("idempotency_keys", sa.Column("scope_conversation_id", sa.UUID()), schema="chat")
    op.create_index(
        "app_idempotency_keys_conversation_idx",
        "idempotency_keys",
        ["scope_conversation_id"],
        schema="chat",
    )


def downgrade() -> None:
    # PostgreSQL rejects restoring uniqueness if the newer schema already contains multiple conversations.
    op.create_unique_constraint(
        "conversations_actor_id_persona_id_key", "conversations", ["actor_id", "persona_id"], schema="chat"
    )
    op.drop_column("idempotency_keys", "scope_conversation_id", schema="chat")
    op.drop_column("conversations", "title", schema="chat")
    op.execute(
        "CREATE TRIGGER touch_updated_at BEFORE UPDATE ON chat.conversations "
        "FOR EACH ROW EXECUTE FUNCTION chat.touch_updated_at()"
    )
