-- Apply as the schema owner after provisioning the restricted mailhub_sync role.
BEGIN;
CREATE TABLE IF NOT EXISTS mail_shared_projects (
    share_id uuid PRIMARY KEY,
    tenant_id text NOT NULL CHECK (btrim(tenant_id) <> ''),
    subject_id text NOT NULL CHECK (btrim(subject_id) <> ''),
    project_key bytea NOT NULL CHECK (octet_length(project_key) = 32),
    published_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    expires_at timestamptz NOT NULL,
    payload bytea NOT NULL CHECK (octet_length(payload) BETWEEN 29 AND 262144),
    CHECK (published_at < expires_at AND expires_at <= published_at + interval '168 hours')
);
CREATE INDEX IF NOT EXISTS mail_shared_projects_active
    ON mail_shared_projects (tenant_id, expires_at DESC);
ALTER TABLE mail_shared_projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE mail_shared_projects FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS shared_read ON mail_shared_projects;
CREATE POLICY shared_read ON mail_shared_projects FOR SELECT TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
       AND nullif(current_setting('mailhub.subject_id', true), '') IS NOT NULL
       AND expires_at > statement_timestamp());

DROP POLICY IF EXISTS shared_publish ON mail_shared_projects;
CREATE POLICY shared_publish ON mail_shared_projects FOR INSERT TO mailhub_sync
    WITH CHECK (tenant_id = current_setting('mailhub.tenant_id', true)
            AND subject_id = current_setting('mailhub.subject_id', true)
            AND published_at = statement_timestamp());

DROP POLICY IF EXISTS shared_update ON mail_shared_projects;
CREATE POLICY shared_update ON mail_shared_projects FOR UPDATE TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
       AND subject_id = current_setting('mailhub.subject_id', true)
       AND expires_at > statement_timestamp())
    WITH CHECK (tenant_id = current_setting('mailhub.tenant_id', true)
            AND subject_id = current_setting('mailhub.subject_id', true)
            AND published_at = statement_timestamp());

DROP POLICY IF EXISTS shared_revoke ON mail_shared_projects;
CREATE POLICY shared_revoke ON mail_shared_projects FOR DELETE TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
       AND subject_id = current_setting('mailhub.subject_id', true)
       AND expires_at > statement_timestamp());

REVOKE ALL ON mail_shared_projects FROM PUBLIC;
GRANT SELECT, DELETE,
    INSERT (share_id, tenant_id, subject_id, project_key, expires_at, payload),
    UPDATE (published_at, expires_at, payload)
    ON mail_shared_projects TO mailhub_sync;
COMMIT;
