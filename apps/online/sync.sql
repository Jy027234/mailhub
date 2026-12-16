-- Apply with psql -v ON_ERROR_STOP=1 -f sync.sql after MailHub migrations 1..23.
-- Provision mailhub_sync separately. Never grant this role to the online reader.
BEGIN;

CREATE TABLE IF NOT EXISTS mail_online_sync (
    connection_id UUID PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    sealed_password BYTEA NOT NULL CHECK (octet_length(sealed_password) > 28),
    uid_validity TEXT NOT NULL,
    last_sync_at TIMESTAMPTZ NOT NULL,
    visible BIGINT NOT NULL CHECK (visible >= 0),
    total BIGINT NOT NULL CHECK (total >= visible),
    remaining BIGINT NOT NULL CHECK (remaining >= 0),
    error TEXT CHECK (error IN ('imap_unavailable', 'imap_auth_failed')),
    FOREIGN KEY (tenant_id, connection_id)
        REFERENCES mail_connections (tenant_id, connection_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS mail_online_sync_owner
    ON mail_online_sync (tenant_id, subject_id);

-- The existing tenant policies remain in force. Further restrict only this
-- role to its current user's online IMAP connections and their projections.
DROP POLICY IF EXISTS online_owner ON mail_connections;
CREATE POLICY online_owner ON mail_connections AS RESTRICTIVE TO mailhub_sync
    USING (subject_id = current_setting('mailhub.subject_id', true)
           AND provider = 'imap_smtp'
           AND credential_ref = 'online-imap://' || connection_id::text);

DROP POLICY IF EXISTS online_owner ON mail_threads;
CREATE POLICY online_owner ON mail_threads AS RESTRICTIVE TO mailhub_sync
    USING (EXISTS (SELECT 1 FROM mail_connections c
                   WHERE c.tenant_id = mail_threads.tenant_id
                     AND c.connection_id = mail_threads.connection_id));

DROP POLICY IF EXISTS online_owner ON mail_messages;
CREATE POLICY online_owner ON mail_messages AS RESTRICTIVE TO mailhub_sync
    USING (EXISTS (SELECT 1 FROM mail_connections c
                   WHERE c.tenant_id = mail_messages.tenant_id
                     AND c.connection_id = mail_messages.connection_id));

ALTER TABLE mail_online_sync ENABLE ROW LEVEL SECURITY;
ALTER TABLE mail_online_sync FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS online_owner ON mail_online_sync;
CREATE POLICY online_owner ON mail_online_sync TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
           AND subject_id = current_setting('mailhub.subject_id', true)
           AND EXISTS (SELECT 1 FROM mail_connections c
                       WHERE c.tenant_id = mail_online_sync.tenant_id
                         AND c.subject_id = mail_online_sync.subject_id
                         AND c.connection_id = mail_online_sync.connection_id));

REVOKE ALL ON mail_online_sync FROM PUBLIC;
GRANT SELECT, INSERT, DELETE,
    UPDATE (sealed_password, uid_validity, last_sync_at, visible, total, remaining, error)
    ON mail_online_sync TO mailhub_sync;
GRANT SELECT (tenant_id, subject_id, connection_id, email_address, provider,
              credential_ref, status, revision, credential_version),
    INSERT (tenant_id, subject_id, connection_id, email_address, provider, credential_ref,
            status, revision, created_at, updated_at, content_mode),
    UPDATE (status, revision, updated_at, credential_version)
    ON mail_connections TO mailhub_sync;
GRANT SELECT (tenant_id, connection_id), DELETE,
    INSERT (thread_id, tenant_id, connection_id, provider_thread_ref,
            normalized_subject, participant_addresses, latest_at, message_count, revision)
    ON mail_threads TO mailhub_sync;
GRANT SELECT (message_id, tenant_id, connection_id, provider_message_ref,
              subject, sender_address, received_at), DELETE,
    INSERT (message_id, tenant_id, connection_id, thread_id, provider_message_ref,
            internet_message_id, sender_address, recipient_addresses, subject, received_at,
            content_sha256, revision, provider_metadata, analysis_status, observed_pending)
    ON mail_messages TO mailhub_sync;
COMMIT;
