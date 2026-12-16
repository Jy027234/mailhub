-- Run as the schema owner after sync.sql. Drafts and message content stay out of this table.
BEGIN;
CREATE TABLE IF NOT EXISTS mail_online_outbox (
    preview_id UUID PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    connection_id UUID NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('compose', 'reply', 'forward')),
    status TEXT NOT NULL DEFAULT 'unknown' CHECK (status IN ('unknown', 'accepted', 'failed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, connection_id)
        REFERENCES mail_connections (tenant_id, connection_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS mail_online_outbox_history
    ON mail_online_outbox (tenant_id, subject_id, created_at DESC);

ALTER TABLE mail_online_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE mail_online_outbox FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS online_owner ON mail_online_outbox;
CREATE POLICY online_owner ON mail_online_outbox TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
           AND subject_id = current_setting('mailhub.subject_id', true)
           AND EXISTS (SELECT 1 FROM mail_connections c
                       WHERE c.tenant_id = mail_online_outbox.tenant_id
                         AND c.subject_id = mail_online_outbox.subject_id
                         AND c.connection_id = mail_online_outbox.connection_id));

REVOKE ALL ON mail_online_outbox FROM PUBLIC;
GRANT SELECT, INSERT (preview_id, tenant_id, subject_id, connection_id, action), UPDATE (status)
    ON mail_online_outbox TO mailhub_sync;
GRANT SELECT (internet_message_id) ON mail_messages TO mailhub_sync;
COMMIT;
