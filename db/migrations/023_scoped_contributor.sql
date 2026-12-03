-- SCOPED_CONTRIBUTOR: a principal that reads everything but writes only where an
-- explicit, server-enforced write scope allows: WORK contributions (item updates,
-- activities, captures) and/or pages under declared path prefixes. An optional
-- content guard refuses writes whose text matches a named rule set. Like the
-- other scoped modes it is fail-closed: a SCOPED_CONTRIBUTOR without a scope row
-- can write nothing.
DO $$
DECLARE constraint_name text;
BEGIN
    SELECT conname INTO STRICT constraint_name FROM pg_constraint
      WHERE conrelid = 'docplane.principals'::regclass AND contype = 'c'
        AND pg_get_constraintdef(oid) LIKE '%authorization_mode%';
    EXECUTE format('ALTER TABLE docplane.principals DROP CONSTRAINT %I', constraint_name);
END $$;
ALTER TABLE docplane.principals ADD CONSTRAINT principals_authorization_mode_check CHECK (
    authorization_mode IN ('CONTRIBUTOR', 'SCOPED_AUTOMATION', 'WORK_COLLABORATOR', 'SCOPED_CONTRIBUTOR')
    AND (authorization_mode <> 'SCOPED_AUTOMATION' OR principal_kind = 'AUTOMATION')
    AND (authorization_mode <> 'WORK_COLLABORATOR' OR principal_kind IN ('AGENT', 'AUTOMATION'))
    AND (authorization_mode <> 'SCOPED_CONTRIBUTOR' OR principal_kind IN ('AGENT', 'AUTOMATION'))
);

CREATE TABLE docplane.principal_write_scopes (
    principal_id uuid PRIMARY KEY REFERENCES docplane.principals(principal_id) ON DELETE CASCADE,
    work_write boolean NOT NULL,
    page_path_prefixes text[] NOT NULL DEFAULT '{}',
    content_guard text CHECK (content_guard IS NULL OR content_guard IN ('FINANCIAL_IDENTIFIERS')),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (cardinality(page_path_prefixes) <= 32),
    CHECK (work_write OR cardinality(page_path_prefixes) > 0)
);

COMMENT ON TABLE docplane.principal_write_scopes IS
    'Write scope and optional content guard for SCOPED_CONTRIBUTOR principals, enforced by docs-api.';
