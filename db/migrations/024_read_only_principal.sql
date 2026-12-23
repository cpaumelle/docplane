-- READ_ONLY: a principal that may read everything a contributor can read and
-- mutate nothing (apart from revoking its own token). Authorization is enforced
-- in docs-api's central dependency; this migration only admits the new mode.
--
-- Additive: no table, column or row changes. Existing principals keep their mode.
-- Rollback to an API that predates READ_ONLY needs no schema change: such an API
-- cannot authenticate a READ_ONLY token, because read-only credentials are stored
-- under a domain-separated digest that only this API computes.
DO $$
DECLARE constraint_name text;
BEGIN
    SELECT conname INTO STRICT constraint_name FROM pg_constraint
      WHERE conrelid = 'docplane.principals'::regclass AND contype = 'c'
        AND pg_get_constraintdef(oid) LIKE '%authorization_mode%';
    EXECUTE format('ALTER TABLE docplane.principals DROP CONSTRAINT %I', constraint_name);
END $$;
ALTER TABLE docplane.principals ADD CONSTRAINT principals_authorization_mode_check CHECK (
    authorization_mode IN ('CONTRIBUTOR', 'SCOPED_AUTOMATION', 'WORK_COLLABORATOR', 'SCOPED_CONTRIBUTOR', 'READ_ONLY')
    AND (authorization_mode <> 'SCOPED_AUTOMATION' OR principal_kind = 'AUTOMATION')
    AND (authorization_mode <> 'WORK_COLLABORATOR' OR principal_kind IN ('AGENT', 'AUTOMATION'))
    AND (authorization_mode <> 'SCOPED_CONTRIBUTOR' OR principal_kind IN ('AGENT', 'AUTOMATION'))
);
