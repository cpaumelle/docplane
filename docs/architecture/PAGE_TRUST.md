# Page trust and maintenance

DocPlane keeps content revision, metadata classification and verification
separate.

- A page has a stable resource identity and a mutable content revision.
- Classification records workspace, publication state, knowledge class,
  criticality, provenance (`AUTHORED` or `GENERATED`) and accountable owner.
- Verification applies to one exact content revision and becomes outdated after
  any later edit.
- Expiry and maintenance queues create visible work. They never rewrite,
  reclassify or archive content automatically.
- Workspaces classify state and do not grant permissions. Contributors have the
  same document access; scoped principals are limited as described in
  [Agent interface](AGENT_INTERFACE.md#identity).
- Usage statistics are review evidence owned by the dashboard and are not part of
  page authority.

## Two ways to change classification

Classification can change by two routes with different concurrency and revision
semantics. Choose by what must happen to the page's content revision and
verification.

| | Publication `PATCH_METADATA` | `POST /api/v1/pages/{id}/classification` and `/owner` |
|---|---|---|
| Fields | `title`, `nav_path`, `workspace_key`, `knowledge_class`, `criticality` | workspace, publication state, knowledge class, criticality, owner, review due, provenance (`/owner`: owner only) |
| Concurrency token | `expected_revision` on the operation (the content revision) | `expected_metadata_version` in the body |
| Content `revision` | rotates | unchanged |
| `version` and `docs.page_versions` snapshot | incremented, previous state snapshotted | unchanged; the previous classification goes to `docs.page_metadata_history` |
| `metadata_version` | incremented | incremented |
| `VERIFIED` pages | become `OUTDATED` | stay `VERIFIED` |
| Evidence | the change's publication receipt | the route's idempotent receipt and audit event |

Publication treats any touched page as a new revision, so a metadata-only
publication invalidates verification even though the body is identical. Use the
independent routes when classification must not invalidate a verified revision.
This is existing behaviour; the receipt now states it rather than leaving it to be
inferred.

## Publication receipt evidence

`publication_receipt` (`direct-publication-v1`) lists every page the publication
touched under `pages`, sorted by path, and counts them in `pages_content_changed`
and `pages_metadata_changed`. Per page:

- `resource_id`, `created`, `path_before` and `path_after`
- `revision_before` and `revision_after`, `version_before` and `version_after`,
  `metadata_version_before` and `metadata_version_after`
- `content_sha256_before` and `content_sha256_after` (SHA-256 of the UTF-8 page body)
- `content_changed`: the body hashes differ
- `metadata_changed` and `metadata_fields_changed`: a classification field (path,
  title, navigation, status, workspace, publication state, knowledge class, owner,
  criticality, review flag) or `metadata_version` differs
- `verification_state_before` and `verification_state_after`

Fields for a created page that have no previous state are `null`, and
`content_changed` and `metadata_changed` are `true`. The block is evidence only: it
does not take part in revision checks, concurrency or verification. Receipts stored
before it existed have no `pages` key, and an idempotent replay returns the stored
receipt unchanged.

## Verification on demand

A verification request (`/api/v1/verification-requests`) asks an agent to check
a page, a section or a model entity's pages against reality. It carries a
briefing with each page's exact revision. A change to a model entity can mint a
request for the pages linked to it (graph ripple). Expiry is a prompt only;
there is no scheduled re-verification.

The briefing states a correction policy per page
(`docs-api/app/verification_api.py`): ordinary pages may be corrected by direct
publication, while `OPERATIONAL_CRITICAL` and `POLICY_REQUIRED` pages should get
a pending change for a human. This is guidance to the executing agent, not a
publication gate.

## Safety boundary

Publication does not require review. Exact revision checks, immutable
page-version snapshots, audit events, release certification and rollback
provide the safety boundary. A `GENERATED` page can be changed only by its
declaring generator; fix it by regenerating.
