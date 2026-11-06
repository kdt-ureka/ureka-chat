"""Versioned chat schema, sourced from ureka-docs d8a8a39 ERD v1.1.

New service databases only. Applying migrations is an explicit operator action.
DDL structure does not implement cross-row business invariants by itself.
"""

from alembic import op

revision = "0001_chat_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.get_bind().exec_driver_sql(SCHEMA_SQL)


def downgrade() -> None:
    raise RuntimeError("Destructive schema downgrade is intentionally disabled; restore a verified backup")


SCHEMA_SQL = r"""
CREATE SCHEMA IF NOT EXISTS chat;

CREATE TABLE chat.chat_requests (
    chat_request_id UUID NOT NULL,
    actor_id UUID NOT NULL,
    conversation_id UUID NOT NULL,
    persona_id UUID NOT NULL,
    user_message_id UUID NOT NULL,
    assistant_message_id UUID DEFAULT NULL,
    status TEXT DEFAULT 'PROCESSING' NOT NULL,
    input_snapshot JSONB NOT NULL,
    usage_date DATE NOT NULL,
    usage_kind TEXT DEFAULT 'CHAT' NOT NULL,
    error_code TEXT DEFAULT NULL,
    error_message TEXT DEFAULT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    completed_at TIMESTAMPTZ DEFAULT NULL,
    processing_deadline_at TIMESTAMPTZ NOT NULL,
    lease_owner TEXT,
    lease_until TIMESTAMPTZ,
    PRIMARY KEY (chat_request_id),
    UNIQUE (user_message_id),
    UNIQUE (assistant_message_id),
    UNIQUE (chat_request_id, conversation_id, actor_id, persona_id),
    CHECK (status IN ('PROCESSING','COMPLETED','FAILED')),
    CHECK (jsonb_typeof(input_snapshot)='object'),
    CHECK (status <> 'COMPLETED' OR assistant_message_id IS NOT NULL),
    CHECK (status <> 'FAILED' OR error_code IS NOT NULL),
    CHECK ((status='PROCESSING' AND completed_at IS NULL) OR (status IN ('COMPLETED','FAILED') AND completed_at IS NOT NULL)),
    CHECK (usage_kind = 'CHAT'),
    CHECK (processing_deadline_at > created_at)
);

CREATE TABLE chat.conversations (
    conversation_id UUID NOT NULL,
    actor_id UUID NOT NULL,
    persona_id UUID NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (conversation_id),
    UNIQUE (actor_id, persona_id),
    UNIQUE (conversation_id, actor_id, persona_id)
);

CREATE TABLE chat.daily_message_usage (
    actor_id UUID NOT NULL,
    usage_date DATE NOT NULL,
    usage_kind TEXT DEFAULT 'CHAT' NOT NULL,
    daily_limit INTEGER NOT NULL,
    used_count INTEGER DEFAULT 0 NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (actor_id, usage_date, usage_kind),
    CHECK (usage_kind IN ('CHAT','GENRE_RECOMMENDATION')),
    CHECK (daily_limit >= 0 AND used_count >= 0),
    CHECK (used_count <= daily_limit)
);

CREATE TABLE chat.idempotency_keys (
    idempotency_id UUID NOT NULL,
    actor_id UUID NOT NULL,
    endpoint_key TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    scope_persona_id UUID DEFAULT NULL,
    status TEXT DEFAULT 'PROCESSING' NOT NULL,
    result_ref JSONB DEFAULT '{}'::jsonb NOT NULL,
    http_status SMALLINT DEFAULT NULL,
    response_snapshot JSONB DEFAULT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (idempotency_id),
    UNIQUE (actor_id, endpoint_key, key_hash),
    CHECK (status IN ('PROCESSING','COMPLETED','FAILED','INVALIDATED')),
    CHECK (expires_at > created_at),
    CHECK (jsonb_typeof(result_ref)='object'),
    CHECK (response_snapshot IS NULL OR jsonb_typeof(response_snapshot)='object')
);

CREATE TABLE chat.ignored_contents (
    actor_id UUID NOT NULL,
    user_id UUID NOT NULL,
    content_id UUID NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (user_id, content_id),
    CHECK (expires_at > created_at)
);

CREATE TABLE chat.messages (
    message_id UUID NOT NULL,
    conversation_id UUID NOT NULL,
    sequence_no BIGINT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    payload JSONB DEFAULT '{}'::jsonb NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    completed_at TIMESTAMPTZ DEFAULT NULL,
    PRIMARY KEY (message_id),
    UNIQUE (conversation_id, sequence_no),
    UNIQUE (message_id, conversation_id),
    CHECK (sequence_no > 0),
    CHECK (role IN ('USER','ASSISTANT')),
    CHECK (status IN ('PROCESSING','COMPLETED','FAILED')),
    CHECK (jsonb_typeof(payload)='object'),
    CHECK (completed_at IS NULL OR completed_at >= created_at),
    CHECK ((status='PROCESSING' AND completed_at IS NULL) OR (status IN ('COMPLETED','FAILED') AND completed_at IS NOT NULL))
);

CREATE TABLE chat.participants (
    actor_id UUID NOT NULL,
    kind TEXT NOT NULL,
    user_id UUID,
    status TEXT DEFAULT 'ACTIVE' NOT NULL,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (actor_id),
    UNIQUE (actor_id,user_id),
    UNIQUE (user_id),
    CHECK (kind IN ('MEMBER','GUEST')),
    CHECK (status IN ('ACTIVE','BLOCKED')),
    CHECK ((kind='MEMBER' AND user_id IS NOT NULL AND expires_at IS NULL) OR (kind='GUEST' AND user_id IS NULL AND expires_at IS NOT NULL))
);

CREATE TABLE chat.personas (
    persona_id UUID NOT NULL,
    owner_actor_id UUID,
    owner_user_id UUID DEFAULT NULL,
    kind TEXT NOT NULL,
    display_name TEXT NOT NULL,
    definition JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (persona_id),
    UNIQUE (owner_user_id),
    CHECK ((kind='SYSTEM' AND owner_user_id IS NULL) OR (kind='CUSTOM' AND owner_user_id IS NOT NULL)),
    CHECK (char_length(btrim(display_name)) > 0),
    CHECK (kind <> 'CUSTOM' OR (char_length(display_name) BETWEEN 1 AND 20 AND display_name !~ E'[\n\r]')),
    CHECK (jsonb_typeof(definition)='object'),
    CHECK ((kind='SYSTEM' AND owner_actor_id IS NULL) OR (kind='CUSTOM' AND owner_actor_id IS NOT NULL))
);

CREATE TABLE chat.recommendation_items (
    item_id UUID NOT NULL,
    run_id UUID NOT NULL,
    rank SMALLINT NOT NULL,
    content_id UUID NOT NULL,
    display_snapshot JSONB NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (item_id),
    UNIQUE (run_id, rank),
    UNIQUE (run_id, content_id),
    CHECK (rank BETWEEN 1 AND 3),
    CHECK (char_length(btrim(reason)) > 0),
    CHECK (jsonb_typeof(display_snapshot)='object')
);

CREATE TABLE chat.recommendation_runs (
    run_id UUID NOT NULL,
    actor_id UUID NOT NULL,
    persona_id UUID NOT NULL,
    conversation_id UUID DEFAULT NULL,
    chat_request_id UUID DEFAULT NULL,
    input_snapshot JSONB NOT NULL,
    execution_versions JSONB DEFAULT '{}'::jsonb NOT NULL,
    status TEXT DEFAULT 'PROCESSING' NOT NULL,
    result_count SMALLINT DEFAULT 0 NOT NULL,
    notice TEXT DEFAULT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    completed_at TIMESTAMPTZ DEFAULT NULL,
    PRIMARY KEY (run_id),
    UNIQUE (chat_request_id),
    CHECK (chat_request_id IS NULL OR conversation_id IS NOT NULL),
    CHECK (jsonb_typeof(input_snapshot)='object'),
    CHECK (jsonb_typeof(execution_versions)='object'),
    CHECK (status IN ('PROCESSING','COMPLETED','FAILED')),
    CHECK (result_count BETWEEN 0 AND 3),
    CHECK ((status='PROCESSING' AND completed_at IS NULL) OR (status IN ('COMPLETED','FAILED') AND completed_at IS NOT NULL)),
    CHECK ((chat_request_id IS NULL AND conversation_id IS NULL) OR (chat_request_id IS NOT NULL AND conversation_id IS NOT NULL))
);

CREATE TABLE chat.subject_cleanup_receipts (
    subject_id UUID NOT NULL,
    subject_kind TEXT NOT NULL,
    cleanup_request_id UUID NOT NULL,
    status TEXT DEFAULT 'BLOCKED' NOT NULL,
    blocked_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    completed_at TIMESTAMPTZ,
    purge_after TIMESTAMPTZ,
    replay_safe_after TIMESTAMPTZ,
    PRIMARY KEY (subject_kind,subject_id),
    UNIQUE (cleanup_request_id),
    CHECK (subject_kind IN ('MEMBER','GUEST')),
    CHECK (status IN ('BLOCKED','COMPLETED')),
    CHECK ((status='COMPLETED') = (completed_at IS NOT NULL)),
    CHECK (completed_at IS NULL OR completed_at >= blocked_at),
    CHECK ((status='BLOCKED' AND purge_after IS NULL) OR (status='COMPLETED' AND (purge_after IS NULL OR (replay_safe_after IS NOT NULL AND purge_after >= completed_at AND purge_after >= replay_safe_after))))
);

CREATE TABLE chat.user_content_states (
    actor_id UUID NOT NULL,
    user_id UUID NOT NULL,
    content_id UUID NOT NULL,
    is_bookmarked BOOLEAN DEFAULT false NOT NULL,
    is_watched BOOLEAN DEFAULT false NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (user_id,content_id)
);

CREATE TABLE chat.user_ott_providers (
    actor_id UUID NOT NULL,
    user_id UUID NOT NULL,
    ott_provider_id UUID NOT NULL,
    is_active BOOLEAN DEFAULT true NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    PRIMARY KEY (user_id, ott_provider_id)
);

CREATE TABLE chat.watch_click_summaries (
    actor_id UUID NOT NULL,
    content_id UUID NOT NULL,
    first_clicked_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_clicked_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_ott_provider_id UUID NOT NULL,
    PRIMARY KEY (actor_id,content_id),
    CHECK (last_clicked_at >= first_clicked_at)
);
ALTER TABLE chat.chat_requests ADD FOREIGN KEY (conversation_id, actor_id, persona_id) REFERENCES chat.conversations(conversation_id, actor_id, persona_id) ON DELETE CASCADE;
ALTER TABLE chat.chat_requests ADD FOREIGN KEY (user_message_id, conversation_id) REFERENCES chat.messages(message_id, conversation_id) ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE chat.chat_requests ADD FOREIGN KEY (assistant_message_id, conversation_id) REFERENCES chat.messages(message_id, conversation_id) ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE chat.chat_requests ADD FOREIGN KEY (actor_id, usage_date, usage_kind) REFERENCES chat.daily_message_usage(actor_id, usage_date, usage_kind) ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE chat.conversations ADD FOREIGN KEY (persona_id) REFERENCES chat.personas(persona_id) ON DELETE CASCADE;
ALTER TABLE chat.conversations ADD FOREIGN KEY (actor_id) REFERENCES chat.participants(actor_id) ON DELETE CASCADE;
ALTER TABLE chat.daily_message_usage ADD FOREIGN KEY (actor_id) REFERENCES chat.participants(actor_id) ON DELETE CASCADE;
ALTER TABLE chat.idempotency_keys ADD FOREIGN KEY (scope_persona_id) REFERENCES chat.personas(persona_id) ON DELETE SET NULL;
ALTER TABLE chat.idempotency_keys ADD FOREIGN KEY (actor_id) REFERENCES chat.participants(actor_id) ON DELETE CASCADE;
ALTER TABLE chat.ignored_contents ADD FOREIGN KEY (actor_id,user_id) REFERENCES chat.participants(actor_id,user_id) ON DELETE CASCADE;
ALTER TABLE chat.messages ADD FOREIGN KEY (conversation_id) REFERENCES chat.conversations(conversation_id) ON DELETE CASCADE;
ALTER TABLE chat.personas ADD FOREIGN KEY (owner_actor_id,owner_user_id) REFERENCES chat.participants(actor_id,user_id) ON DELETE CASCADE;
ALTER TABLE chat.recommendation_items ADD FOREIGN KEY (run_id) REFERENCES chat.recommendation_runs(run_id) ON DELETE CASCADE;
ALTER TABLE chat.recommendation_runs ADD FOREIGN KEY (persona_id) REFERENCES chat.personas(persona_id) ON DELETE CASCADE;
ALTER TABLE chat.recommendation_runs ADD FOREIGN KEY (conversation_id, actor_id, persona_id) REFERENCES chat.conversations(conversation_id, actor_id, persona_id) ON DELETE CASCADE;
ALTER TABLE chat.recommendation_runs ADD FOREIGN KEY (chat_request_id, conversation_id, actor_id, persona_id) REFERENCES chat.chat_requests(chat_request_id, conversation_id, actor_id, persona_id) ON DELETE CASCADE;
ALTER TABLE chat.recommendation_runs ADD FOREIGN KEY (actor_id) REFERENCES chat.participants(actor_id) ON DELETE CASCADE;
ALTER TABLE chat.user_content_states ADD FOREIGN KEY (actor_id,user_id) REFERENCES chat.participants(actor_id,user_id) ON DELETE CASCADE;
ALTER TABLE chat.user_ott_providers ADD FOREIGN KEY (actor_id,user_id) REFERENCES chat.participants(actor_id,user_id) ON DELETE CASCADE;
ALTER TABLE chat.watch_click_summaries ADD FOREIGN KEY (actor_id) REFERENCES chat.participants(actor_id) ON DELETE CASCADE;
CREATE UNIQUE INDEX app_chat_requests_idx_1 ON chat.chat_requests (conversation_id) WHERE status='PROCESSING';
CREATE INDEX app_chat_requests_idx_2 ON chat.chat_requests (actor_id, created_at DESC);
CREATE INDEX app_chat_requests_idx_3 ON chat.chat_requests (conversation_id);
CREATE INDEX app_conversations_idx_1 ON chat.conversations (persona_id);
CREATE INDEX app_conversations_idx_2 ON chat.conversations (actor_id, updated_at DESC);
CREATE INDEX app_idempotency_keys_idx_1 ON chat.idempotency_keys (expires_at);
CREATE INDEX app_idempotency_keys_idx_2 ON chat.idempotency_keys (scope_persona_id);
CREATE INDEX app_ignored_contents_idx_1 ON chat.ignored_contents (expires_at);
CREATE INDEX participants_expiry_idx ON chat.participants(expires_at);
CREATE INDEX app_recommendation_items_idx_1 ON chat.recommendation_items (content_id);
CREATE INDEX app_recommendation_runs_idx_1 ON chat.recommendation_runs (actor_id, persona_id, created_at DESC);
CREATE INDEX app_recommendation_runs_idx_2 ON chat.recommendation_runs (conversation_id);
CREATE INDEX content_states_actor_idx ON chat.user_content_states(actor_id);
CREATE INDEX app_user_ott_providers_idx_1 ON chat.user_ott_providers (ott_provider_id);
CREATE FUNCTION chat.touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := CURRENT_TIMESTAMP; RETURN NEW; END;
$$;
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON chat.conversations FOR EACH ROW EXECUTE FUNCTION chat.touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON chat.daily_message_usage FOR EACH ROW EXECUTE FUNCTION chat.touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON chat.participants FOR EACH ROW EXECUTE FUNCTION chat.touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON chat.personas FOR EACH ROW EXECUTE FUNCTION chat.touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON chat.user_content_states FOR EACH ROW EXECUTE FUNCTION chat.touch_updated_at();
CREATE TRIGGER touch_updated_at BEFORE UPDATE ON chat.user_ott_providers FOR EACH ROW EXECUTE FUNCTION chat.touch_updated_at();
"""
