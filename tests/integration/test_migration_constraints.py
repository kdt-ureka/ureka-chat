import os
from uuid import uuid4

import psycopg


def test_migration_provides_business_tables_and_operational_metrics():
    url = os.environ["TEST_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")
    with psycopg.connect(url) as connection:
        tables = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'chat'").fetchall()
    assert len(tables) == 22, "AC-T02-PROTECTED"
    assert {
        "guest_genre_budget",
        "paid_call_control",
        "paid_call_rejections",
        "agent_visits",
        "chat_outbox",
        "sqs_metrics",
        "recommendation_watch_clicks",
    } <= {name for (name,) in tables}, "AC-T02-PROTECTED"


def test_database_rejects_duplicate_custom_persona():
    url = os.environ["TEST_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")
    actor, user = uuid4(), uuid4()
    violation = False
    with psycopg.connect(url) as connection:
        connection.execute(
            "INSERT INTO chat.participants(actor_id, kind, user_id) VALUES (%s, 'MEMBER', %s)", (actor, user)
        )
        try:
            for _ in range(2):
                connection.execute(
                    "INSERT INTO chat.personas(persona_id, owner_actor_id, owner_user_id, kind, display_name, definition) VALUES (%s,%s,%s,'CUSTOM','test','{}')",
                    (uuid4(), actor, user),
                )
        except psycopg.errors.UniqueViolation:
            violation = True
        connection.rollback()
    assert violation, "AC-T02-UNIQUE"
