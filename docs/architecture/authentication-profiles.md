# Authentication profiles

DocPlane always uses named bearer principals for protected API reads and writes. The deployment profile controls **how a caller is admitted to obtain that bearer credential**; it does not remove bearer authentication, exact-revision concurrency, publication receipts, expiry, revocation, or audit history.

## Profiles

### `managed` — safe default

Use `DOCPLANE_ACCESS_PROFILE=managed` for public, Internet-reachable, partner-facing, or otherwise externally exposed installations.

- Self-service issuance is disabled.
- `POST /api/v1/auth/self-issue` returns 404.
- An operator issues named HUMAN, AGENT, or AUTOMATION credentials through the bootstrap administration path.
- The bootstrap credential remains operator-only and is never exposed through discovery.
- Every bootstrap operation (eleven: principal and token administration, model custody and execution-contract bootstrap, WORK participant and grant administration) shares one OpenAPI security scheme, `DocPlaneBootstrapToken`, an API key in the `X-DocPlane-Bootstrap-Token` header, and one dependency (`require_bootstrap`). Bootstrap operations do not accept a bearer credential. Responses keep HTTP 403 and are distinguished by code: `BOOTSTRAP_TOKEN_REQUIRED` when the header is absent, `BOOTSTRAP_TOKEN_INVALID` when it does not match; `503 BOOTSTRAP_DISABLED` when no bootstrap token is configured.
- `/.well-known/docplane.json` reports `self_service: false` and the operator-issued procedure.

This is the repository default. An adopter must make an explicit deployment decision before enabling network-position admission.

### `private_fabric` — fabric reachability is admission

Use `DOCPLANE_ACCESS_PROFILE=private_fabric` only when the routed DocPlane hostname is protected by an internal network boundary such as a VPN, private SD-WAN, restricted reverse-proxy middleware, or an equivalent trusted fabric.

A cold agent can discover the contract, call `POST /api/v1/auth/self-issue` through the routed front, receive a short-lived named AGENT contributor token, and use the normal bearer-authenticated API. No host access, bootstrap secret, helper script, sudo, or human approval is required.

Issued authority is constrained by code: AGENT only, CONTRIBUTOR only, mandatory expiry no longer than 24 hours, token hash storage only, audited source evidence, and bounded per-source/global issuance rates. The caller cannot request HUMAN, AUTOMATION, administrator, or permanent authority.

### Self-issue rate-limit contract

The trusted front supplies the observed source address and docs-api stores only
its SHA-256 fingerprint. Limits are isolated by that fingerprint; activity from
one routed source does not consume another source's allowance. The repository
defaults allow:

- a burst of 12 credentials per observed source in 60 seconds;
- a sustained 30 credentials per observed source in 3,600 seconds;
- 300 credentials globally in 3,600 seconds.

All windows are rolling windows, not wall-clock buckets. A rejection is HTTP
429 with `Retry-After` set to the seconds until the oldest issuance in the
limiting window expires. The structured `detail` includes
`SELF_ISSUE_RATE_LIMITED`, `scope`, `limit`, `window_seconds` and
`retry_after_seconds`. `X-RateLimit-Limit` and `X-RateLimit-Remaining: 0` are
also returned.

Successful issuance is logged as `event=self_issue_issued`; throttling is logged
as `event=self_issue_rate_limited` with scope, counts, window and a truncated
source fingerprint. Neither log contains a clear bearer or token hash.

## What self-issue can and cannot create

Self-issue creates only a short-lived `AGENT` contributor. The narrower
identities are always operator-issued through the bootstrap administration
path, whatever the profile:

- `SCOPED_CONTRIBUTOR` principals with contributor reads and explicit WORK or page write grants (see [Scoped contributors](#scoped-contributors)).
- `SCOPED_AUTOMATION` principals for generators and observers, limited to their
  granted artifacts and operations;
- `WORK_COLLABORATOR` participants of the [addressed WORK inbox](work-inbox.md),
  limited to their granted initiatives.

A self-issued token is a general contributor and can write, unless the caller opts
into a [read-only credential](#read-only-credentials) with `{"read_only": true}`.

Opt-in read-only self-issue does **not** stop an independently authorised client
from requesting a new contributor token: self-issue is still admitted by network
position, so the same host can call it again without `read_only`. The restriction
protects a credential that is handed to a client; it is not a boundary around the
host that mints it. Keep a client's path away from the self-issue route if it must
never hold write authority (see [Trust boundary](#trust-boundary)).

## Trust boundary

`private_fabric` deliberately treats reachability of the routed internal hostname as the admission decision. This is the same high-level boundary used by the legacy internal Docs API it replaced, upgraded from a shared retrievable key to short-lived, individually attributable capabilities.

Admission is dual-gated:

1. docs-api must have `DOCPLANE_ACCESS_PROFILE=private_fabric`;
2. the request must traverse the trusted front's exact self-issue route, which overwrites source metadata and injects `X-DocPlane-Fabric-Admission: 1`.

Neither gate is sufficient alone. Direct access to docs-api cannot self-issue, even in private-fabric mode. Caller-supplied internal admission headers are cleared on other API routes.

Keep the direct docs-api port loopback-only or otherwise unreachable from untrusted networks. Enabling `private_fabric` on a publicly reachable routed hostname grants any reachable client the ability to mint a short-lived contributor credential.

The same applies to scoped clients inside the fabric. A browser architect or
other inbox participant whose network path can reach the self-issue route can
mint a contributor token next to its scoped one. Keep such clients' paths away
from `/api/v1/auth/self-issue`; see [Addressed WORK inbox](work-inbox.md#security-caveats).

### Narrowing self-issue admission

Reachability can be wider than the set of callers that should self-issue: for example a host on the fabric that runs agents with their own credentials, or a site's public address that the reverse proxy also admits. A deployment can narrow admission without changing the rest of the front.

The front's self-issue route includes every `*.conf` file in `/etc/nginx/docplane/self-issue-admission.d/`. With nothing mounted there, admission is unchanged. Mount a directory read-only on the `docs-web` service, in the deployment's own compose override, with a file of nginx `realip` and `access` directives:

```nginx
set_real_ip_from 172.23.0.1;   # the routed proxy, as the front sees it
real_ip_header   X-Forwarded-For;
real_ip_recursive off;          # the LAST hop only
deny  10.20.0.5;                # a host that must not self-issue
allow 10.0.0.0/8;               # the fabric
deny  all;
```

- **The client is the last `X-Forwarded-For` hop,** which the routed proxy appends from its TCP peer. Trust only the proxy's address, and keep `real_ip_recursive off`: a proxy that trusts client-written forwarding headers passes earlier hops through, and those can be forged.
- **The policy also corrects the source evidence.** The front sends the client it determined as `X-DocPlane-Source-IP` and `X-Forwarded-For`, so the stored source fingerprint and the per-source rate limits apply to each client, not to the proxy.
- **It fails closed.** If the proxy reaches the front from an address the policy does not trust, every caller is seen as the proxy and `deny all` refuses self-issue until the policy is corrected.
- **Refusal comes before the method check,** so a `GET` probe returns 403 to a refused caller and 405 to an admitted one, without minting a credential.
- After changing a mounted policy, run `nginx -t` and `nginx -s reload` in the `docs-web` container.

`scripts/tests/test_front_self_issue_admission.sh` exercises the route with and without a policy, using real containers.

## Scoped contributors

A principal issued through `POST /api/v1/bootstrap/principals` with a `write_scope` is a
`SCOPED_CONTRIBUTOR` (kind `AGENT` or `AUTOMATION`). It reads everything a contributor reads and
writes only what its scope names. docs-api enforces this; the client cannot widen it.

```json
{"display_name": "notes-writer", "principal_kind": "AGENT",
 "write_scope": {"work_write": true, "page_path_prefixes": ["team-notes/"],
                 "content_guard": "FINANCIAL_IDENTIFIERS"}}
```

- **`work_write`** allows WORK item updates (`POST /initiatives/{id}/updates`), activities
  (`POST /initiatives/{id}/activities`) and new captures (`POST /work/captures`). Creating
  initiatives, transitions, dispositions, links and capture triage stay with full contributors.
- **`page_path_prefixes`** (each a safe relative directory ending in `/`) allow the page
  authoring routes: changes, their operations, validate, publish and abandon, and the one-call
  `replace` and `patch`. Only content edits are allowed (`CREATE_PAGE`, `REPLACE_DOCUMENT`,
  `PATCH_TEXT`, `REPLACE_SECTION`, `INSERT_BEFORE_HEADING`, `INSERT_AFTER_HEADING`), every target
  path must lie under a prefix, and the change must be the principal's own. The path checks run
  when an operation is added and again over the whole change at validate and publish.
- Every other write returns `403 PRINCIPAL_WRITE_SCOPE_DENIED`,
  `PRINCIPAL_PAGE_PATH_SCOPE_DENIED`, `PRINCIPAL_CHANGE_OPERATION_DENIED` or
  `PRINCIPAL_CHANGE_SCOPE_DENIED`. A scoped contributor without a scope row writes nothing.
- Writes are attributed to the principal like any contributor's: WORK activity authors, change
  authors and the event ledger carry its `principal_id`. `GET /api/v1/me` reports
  `authorization_mode` and `write_scope`.

### Scope belongs to the credential, not the host

A scoped contributor's limits apply to its own token. Under `private_fabric`, self-issue needs no
existing credential, only a request through the front's self-issue route, so a client whose network
path reaches that route can mint a separate general `AGENT` contributor token beside its scoped one.
A scope is therefore a guarantee only where self-issue is off (`managed`, the default) or where
[admission is narrowed](#narrowing-self-issue-admission) so the scoped client's host cannot self-issue.

### Closed request bodies

`POST /api/v1/bootstrap/principals` refuses unknown fields with `422` (`extra_forbidden`, naming the
field) at the top level, inside `write_scope` and inside each `artifact_scopes` entry. A misspelt
`write_scopes` or `content_guards` is an error, never silently dropped: dropping it would issue a
broader principal than the operator asked for. `metadata` stays a free-form object. Bodies that use
only the documented fields (`display_name`, `principal_kind`, `expires_at`, `metadata`,
`artifact_scopes`, `write_scope`) are unaffected.

## Read-only credentials

A `READ_ONLY` principal reads everything a contributor reads and mutates nothing. Request one
with `"read_only": true` on `POST /api/v1/bootstrap/principals` (any `principal_kind`) or on
`POST /api/v1/auth/self-issue` (private-fabric profile; the token keeps the mandatory expiry).
Omitting the field, or sending `false`, keeps the existing behaviour.

- **Closed input.** `read_only` must be a JSON boolean. Unknown fields, strings and numbers are
  `422`, and so is `read_only: true` combined with `write_scope` or `artifact_scopes`. The
  self-issue body is closed too: a misspelt `read_onyl` is refused and mints nothing, rather
  than silently issuing a contributor.
- **Enforcement.** The central bearer dependency refuses every method except `GET`, `HEAD` and
  `OPTIONS` with `403 PRINCIPAL_READ_ONLY`, before any route code runs, so WORK, MODEL, OBSERVE,
  publication, reorganisation, verification, events and the dashboard APIs are covered together.
  No `POST`, `PUT`, `PATCH` or `DELETE` route is a pure read: change validation and plan analysis
  persist receipts, so they are refused as well. The only write a read-only credential may make is
  its own revocation, plus the `last_used_at` accounting every authenticated request performs.
- **Description.** `/api/v1/me` and `/api/v1/capabilities` report `role` and `authorization_mode`
  `READ_ONLY`, `read_only: true`, and `author`, `publish`, `rollback` and `events.append` as false.
  Issuance responses carry the same `role` and `authorization_mode`.
- **Self-revocation.** `POST /api/v1/auth/self-revoke` (any valid token, no body) revokes the token
  that authenticated the request and nothing else: the caller supplies no token id, other tokens of
  the principal keep working, and the principal stays `ACTIVE`. The next request with the revoked
  token is `403 AUTH_PRINCIPAL_INACTIVE`. An `AUTH_TOKEN_SELF_REVOKED` event records principal, token id
  and prefix, never credential material. Bootstrap revocation of a principal or token is unchanged.

### Rolling back past READ_ONLY

Migration `024` only widens two `docplane.principals` checks, so a rollback restores the previous
image and leaves the schema. Code from before this feature authenticates any token whose principal has
status `ACTIVE` and treats an unknown `authorization_mode` as a **full contributor**, which is the hazard
described under [Rolling back the image](#rolling-back-the-image). READ_ONLY closes it in the data:

- A READ_ONLY principal is live as status `ACTIVE_READ_ONLY` and never `ACTIVE`. Both issuance routes
  write it, and a database `CHECK` refuses any row that pairs `READ_ONLY` with `ACTIVE`, or
  `ACTIVE_READ_ONLY` with another mode.
- The previous code reads `ACTIVE_READ_ONLY` as inactive and answers `403 AUTH_PRINCIPAL_INACTIVE` for
  every token of that principal, including one it mints itself (its bootstrap token route returns
  `409 PRINCIPAL_NOT_ACTIVE`) or one planted with a plain digest.
- The same `CHECK` stops the previous code's reactivation step (`SET status = 'ACTIVE'`) from
  taking effect on a read-only principal. Do not drop the constraints when rolling back.

No suspension step is needed, unlike scoped contributors. The regression runs the real previous docs-api
against the migrated schema (`test_the_previous_api_cannot_authenticate_a_read_only_identity`, with
`DOCPLANE_PREVIOUS_API_DIR` pointing at a checkout of the previous commit; CI does this). With the
protection removed the same probe gets `200` and `201` from the previous API.

Verify the prerequisite before and after a rollback:

1. No read-only principal is `ACTIVE`: `SELECT count(*) FROM docplane.principals WHERE authorization_mode = 'READ_ONLY' AND status = 'ACTIVE';` must return `0`.
2. The constraints are present: `SELECT conname FROM pg_constraint WHERE conrelid = 'docplane.principals'::regclass AND conname IN ('principals_status_check', 'principals_authorization_mode_check');` returns both.
3. After restoring the previous image, a read-only token must be refused: `GET /api/v1/me` answers `403 AUTH_PRINCIPAL_INACTIVE`.

To restore a suspended read-only principal after rolling forward, set it to `ACTIVE_READ_ONLY`; the
constraint rejects `ACTIVE`.

### Rolling back the image

Migration `023` is additive, so a rollback restores the previous image and leaves the schema. Code from
before this feature does not know `SCOPED_CONTRIBUTOR`: it treats such a principal as a **full
contributor**. Rehearsed on a disposable PostgreSQL, the same scoped credential that is refused
`POST /api/v1/initiatives` with `403 PRINCIPAL_WRITE_SCOPE_DENIED` here creates an initiative
(`201`) on the previous code. Therefore, before restoring a pre-023 image while any scoped
contributor is active, suspend them, and restore them after rolling forward:

1. Record and suspend: `UPDATE docplane.principals SET status = 'SUSPENDED' WHERE authorization_mode = 'SCOPED_CONTRIBUTOR' AND status = 'ACTIVE' RETURNING principal_id;` Keep the returned ids.
2. Restore the previous image. The suspended credentials answer `403 AUTH_PRINCIPAL_INACTIVE` on both versions.
3. After rolling forward, set exactly the recorded ids back to `ACTIVE`; the scope row is untouched and enforcement resumes.

Do not delete the scope rows or drop the constraint: existing `SCOPED_CONTRIBUTOR` principals would
then violate it. Revoking a token (not suspending the principal) is also safe but is not reversible.

### Content guard

`content_guard: FINANCIAL_IDENTIFIERS` scans every write request from the principal before the
route runs: every JSON string, object keys included, and every query value. A match refuses the
request with `422 CONTENT_GUARD_REFUSED`, naming the guard, the `rule` and the JSON pointer of
the field. The matched text is never returned, logged or stored, and nothing from the request is
written. Rules: `currency_amount` (a number beside a currency symbol or ISO 4217 code),
`iban` (mod-97 valid), `card_number` (Luhn valid), `sort_code` (`NN-NN-NN`, or six digits
labelled as a sort code), `account_number` (six to ten digits labelled as an account) and `bic`
(valid country code, with a digit in the location or branch part, or labelled BIC/SWIFT).

The guard is conservative on purpose: it refuses some non-financial text (a shell `$1` reads as
a dollar amount) rather than pass a real value. Counts, sizes, dates, versions, revisions,
hashes, UUIDs and addresses pass. It is a backstop for a writer that must never publish such
values, not a data-loss-prevention system: it cannot recognise a value written in words.

## Configuration

```dotenv
# Safe default
DOCPLANE_ACCESS_PROFILE=managed

# Internal-only deployment
# DOCPLANE_ACCESS_PROFILE=private_fabric
# DOCPLANE_SELF_ISSUE_TTL_SECONDS=86400
# DOCPLANE_SELF_ISSUE_SOURCE_BURST_LIMIT=12
# DOCPLANE_SELF_ISSUE_SOURCE_BURST_WINDOW_SECONDS=60
# DOCPLANE_SELF_ISSUE_SOURCE_LIMIT_PER_HOUR=30
# DOCPLANE_SELF_ISSUE_GLOBAL_LIMIT_PER_HOUR=300
```

The TTL is bounded between 300 and 86400 seconds. Rate-limit settings are
bounded in code. Discovery publishes the effective values so clients do not
need to infer deployment-local tuning.

## Machine-readable behavior

`/.well-known/docplane.json` is authoritative. It reports the active profile, whether self-service is enabled, the exact endpoint and method, whether an existing credential is required, fixed principal kind and role, default/maximum TTL, and a complete request example. Agents should follow discovery rather than infer policy from a hostname.

## Non-goals

This is not cryptographic workload identity. A supplied display name is an audit label bound to observed network and user-agent evidence. Deployments needing stronger identity should use `managed` mode or add authenticated ingress, mTLS, workload identity, or an equivalent control.
