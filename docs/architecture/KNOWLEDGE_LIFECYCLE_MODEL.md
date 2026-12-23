# Knowledge lifecycle model

DocPlane separates three kinds of state:

- **Authored knowledge**: versioned pages published from PostgreSQL.
- **Active work**: captures, initiatives and their activities, briefs with named
  items, closure dispositions, links, and addressed inbox messages.
- **Generated release state**: rendered Markdown, navigation, redirects, MkDocs
  output and certification receipts.

Workspaces classify authored or active-work state as Reference, Operations or
Work. They do not grant access. Access depends on the principal's authorization
mode: contributors share the same rights, and the scoped modes are described in
[Agent interface](AGENT_INTERFACE.md#identity).

Publication state, knowledge class, verification state and active-work state are
independent. Editing a verified page makes that verification outdated; it does
not block publication.

Knowledge moves from work to durable domains only through explicit acts:

- promotion from active work to durable knowledge is an explicit contributor
  change, not an automatic reclassification;
- finishing an initiative requires a disposition for know, model and observe
  (updated, not required, or deferred as a visible gap);
- a brief item marked done records a claim with evidence; it never publishes or
  verifies anything.

The domain vocabulary over these kinds of state (`work`, `know`, `model`,
`observe`) is defined in [The four-domain model](DOMAIN_MODEL.md).

## Declared lifecycle, archive status and archive namespaces

The corpus observatory (`corpus_structure.build()`, served by the dashboard
structure endpoints) reports structure. It never changes content, status or
paths, and it never infers quality.

**Status is authoritative.** A page's database `status` (`active` or
`archived`) decides whether it is served, searched and navigable. The
`**Lifecycle:**` line in the Markdown body is a legacy, self-declared signal
(`legacy_lifecycle_canonical` stays `false`). When the two disagree, the status
wins and the disagreement is a finding for a contributor to resolve.

**Declared ARCHIVED but still active.** An active page whose parsed lifecycle
is exactly `ARCHIVED` is reported under the review reason
`LIFECYCLE_STATUS_MISMATCH` in the directory that directly contains it. Each
page is reported once, with its resource ID, path and revision.

- `PAUSED` and `BACKLOG` describe open work, not retired content. They are
  never reported as archived and never counted by this reason.
- The reason is diagnostic. It adds nothing to a candidate's score, because
  these pages already sit inside the direct page count, so a page is never
  counted twice. `HIGH_DIRECT_PAGE_COUNT` and its threshold of 10 are unchanged.
- The report names the possible outcomes and decides none of them. The page is
  retired (`ARCHIVE_PAGE`), retained with its declaration corrected
  (`PATCH_TEXT` or `REPLACE_DOCUMENT`), or misplaced (`MOVE_PAGE`). Choosing is a
  contributor judgement; nothing is applied automatically.

**Archive namespaces.** A directory that has a path segment named exactly
`archive`, at any depth (`archive/`, `archive/plans/`, `network/fabric-v2/archive/`),
is a governed archive namespace: retained history whose pages are expected to be
archived. For such a directory `ARCHIVED_ONLY_SECTION` is not a review reason.
It is listed instead under `review_contract.exclusions`, with the namespace that
excuses it, so the exclusion stays visible. Any other directory that has
archived pages and no active ones is still reported as `ARCHIVED_ONLY_SECTION`:
a working directory that emptied out deserves a human look.

This is a reporting convention only. It adds no physical path policy: archiving
a page changes its status and does not move it, and a page is not required to live
under `archive/`. Adding another governed namespace is a change to this section
first, then to `ARCHIVE_NAMESPACE_SEGMENTS` in `corpus_structure.py`.
