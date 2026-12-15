-- The delivery row owns the work. Deletion, tenant RLS and mailbox ownership
-- therefore apply without a separate queue cleanup or an unscoped data copy.
-- Revisit pre-upgrade deliveries once. A NULL observed_pending means legacy:
-- only audited failures are eligible for publication, never the entire mailbox.
ALTER TABLE mail_messages
    ADD COLUMN analysis_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (analysis_status IN ('pending', 'retry', 'completed', 'review')),
    ADD COLUMN analysis_due_at TIMESTAMPTZ,
    ADD COLUMN observed_pending BOOLEAN,
    ADD COLUMN observed_due_at TIMESTAMPTZ;

CREATE INDEX mail_messages_analysis_queue_idx
    ON mail_messages (tenant_id, connection_id, analysis_due_at NULLS FIRST, received_at, message_id)
    WHERE analysis_status IN ('pending', 'retry');
CREATE INDEX mail_messages_observed_queue_idx
    ON mail_messages (tenant_id, connection_id, observed_due_at NULLS FIRST, received_at, message_id)
    WHERE observed_pending IS TRUE;
CREATE INDEX mail_messages_legacy_observed_idx
    ON mail_messages (tenant_id, connection_id)
    WHERE observed_pending IS NULL;
CREATE INDEX mail_messages_source_idx
    ON mail_messages (tenant_id, connection_id, content_sha256)
    WHERE internet_message_id IS NOT NULL;
