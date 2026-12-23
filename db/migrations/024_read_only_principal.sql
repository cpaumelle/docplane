-- READ_ONLY: a principal that may read everything a contributor can read and
-- mutate nothing (apart from revoking its own token). Authorization is enforced
-- in docs-api's central dependency; this migration admits the new mode and makes
-- rollback to an API that predates it fail closed.
--
-- Rollback isolation. Code from before this migration authenticates any token
-- whose principal has status 'ACTIVE' and treats an unknown authorization_mode as
-- a full contributor. A READ_ONLY principal therefore never has status 'ACTIVE':
-- its live status is 'ACTIVE_READ_ONLY', which that code reads as inactive and
-- refuses (403 AUTH_PRINCIPAL_INACTIVE) for every token the principal holds,
-- including one minted by the old code. The CHECK below is data, not procedure:
-- it also rejects the old code's `status = 'ACTIVE'` if an operator tries to
-- reactivate such a principal after a rollback.
--
-- Additive: no table or column is added and no existing row is changed.
DO $$
DECLARE constraint_name text;
BEGIN
    FOR constraint_name IN
        SELECT conname FROM pg_constraint
         WHERE conrelid = 'docplane.principals'::regclass AND contype = 'c'
           AND (pg_get_constraintdef(oid) LIKE '%authorization_mode%'
                OR pg_get_constraintdef(oid) LIKE '%SUSPENDED%')
    LOOP
        EXECUTE format('ALTER TABLE docplane.principals DROP CONSTRAINT %I', constraint_name);
    END LOOP;
END $$;
ALTER TABLE docplane.principals ADD CONSTRAINT principals_status_check CHECK (
    status IN ('ACTIVE', 'ACTIVE_READ_ONLY', 'SUSPENDED', 'REVOKED')
);
ALTER TABLE docplane.principals ADD CONSTRAINT principals_authorization_mode_check CHECK (
    authorization_mode IN ('CONTRIBUTOR', 'SCOPED_AUTOMATION', 'WORK_COLLABORATOR', 'SCOPED_CONTRIBUTOR', 'READ_ONLY')
    AND (authorization_mode <> 'SCOPED_AUTOMATION' OR principal_kind = 'AUTOMATION')
    AND (authorization_mode <> 'WORK_COLLABORATOR' OR principal_kind IN ('AGENT', 'AUTOMATION'))
    AND (authorization_mode <> 'SCOPED_CONTRIBUTOR' OR principal_kind IN ('AGENT', 'AUTOMATION'))
    -- READ_ONLY is never 'ACTIVE'; 'ACTIVE_READ_ONLY' belongs to READ_ONLY alone.
    AND (authorization_mode <> 'READ_ONLY' OR status <> 'ACTIVE')
    AND (status <> 'ACTIVE_READ_ONLY' OR authorization_mode = 'READ_ONLY')
);
