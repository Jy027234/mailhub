-- Run with the schema owner after creating the restricted mailhub_sync role.
BEGIN;
CREATE TABLE IF NOT EXISTS mail_assistant_state (
    tenant_id text NOT NULL CHECK (btrim(tenant_id) <> ''),
    subject_id text NOT NULL CHECK (btrim(subject_id) <> ''),
    revision bigint NOT NULL CHECK (revision > 0),
    payload bytea NOT NULL,
    PRIMARY KEY (tenant_id, subject_id)
);
ALTER TABLE mail_assistant_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE mail_assistant_state FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mailhub_assistant_owner ON mail_assistant_state;
CREATE POLICY mailhub_assistant_owner ON mail_assistant_state TO mailhub_sync
    USING (tenant_id = current_setting('mailhub.tenant_id', true)
       AND subject_id = current_setting('mailhub.subject_id', true))
    WITH CHECK (tenant_id = current_setting('mailhub.tenant_id', true)
            AND subject_id = current_setting('mailhub.subject_id', true));
REVOKE ALL ON mail_assistant_state FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE (revision, payload) ON mail_assistant_state TO mailhub_sync;
COMMIT;
