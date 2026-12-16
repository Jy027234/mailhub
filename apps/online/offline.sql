-- Apply after sync.sql as schema owner. Consent contains no bearer credentials.
BEGIN;
CREATE TABLE IF NOT EXISTS mail_offline_grants (
    tenant_id text NOT NULL CHECK (btrim(tenant_id) <> ''),
    subject_id text NOT NULL CHECK (btrim(subject_id) <> ''),
    grant_id uuid NOT NULL,
    granted_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, subject_id),
    CHECK (expires_at <= granted_at + interval '168 hours')
);
ALTER TABLE mail_offline_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE mail_offline_grants FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS offline_owner ON mail_offline_grants;
CREATE POLICY offline_owner ON mail_offline_grants TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
       AND subject_id = current_setting('mailhub.subject_id', true))
    WITH CHECK (tenant_id = current_setting('mailhub.tenant_id', true)
            AND subject_id = current_setting('mailhub.subject_id', true));

-- The scheduler can discover active consents for one configured tenant at a
-- time. The scan scope cannot modify consents or read any mailbox contents.
DROP POLICY IF EXISTS offline_discovery ON mail_offline_grants;
CREATE POLICY offline_discovery ON mail_offline_grants FOR SELECT TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
       AND nullif(current_setting('mailhub.subject_id', true), '') IS NULL
       AND current_setting('mailhub.offline_scan', true) = 'on'
       AND expires_at > statement_timestamp());
REVOKE ALL ON mail_offline_grants FROM PUBLIC;
GRANT SELECT, INSERT, DELETE, UPDATE (grant_id, granted_at, expires_at)
    ON mail_offline_grants TO mailhub_sync;
COMMIT;
