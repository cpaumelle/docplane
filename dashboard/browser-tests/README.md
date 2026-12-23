# Browser journeys for authoring (#52)

Keyboard-only Playwright (Chromium) tests for the dashboard and the inline page editor. **Dev and CI only**:
this package is not a dashboard dependency, is excluded from the dashboard image context (`../.dockerignore`),
and is guarded by `../tests/test_browser_tests_isolation.py`.

| Spec | Journey |
|---|---|
| `dashboard-authoring.spec.mjs` | **A.** connect, search, select, Markdown edit, diff, change, validate, publish, with named controls, visible focus and announced status |
| `inline-authoring.spec.mjs` | **B.** visual/source switching (`aria-pressed`), cancellation, focus restoration, no keyboard trap · **B2.** dialog names and the token dialog · **C.** inline diff and revision-bound publish (`expected_revision`, `Idempotency-Key`) · **D.** stale-revision refusal, unpublished Markdown kept, manual rebase and retry, no silent overwrite |

## What runs
Three real processes, all on loopback, plus a disposable migrated PostgreSQL:

- the real docs-api (`serve_docs_api.py`), with only the rendered-site deploy stubbed and a test-only `/__test` router
  that seeds synthetic pages, mints a synthetic contributor token and reports the stored row;
- the real dashboard (`dashboard.combined_app`);
- `front.mjs`, a same-origin proxy standing in for the routed front. Its docs page carries the **real** reader-surface
  script extracted from `mkdocs/overrides/main.html` and the **real** `inline-editor.js` bundle.

## Run locally
```sh
(cd dashboard && npm install --ignore-scripts && npm run build)   # the same asset build the image uses
# a disposable, migrated database: DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASS and the two test secrets as in fresh-instance.yml
cd dashboard/browser-tests && npm ci --ignore-scripts && npx playwright install --with-deps chromium
BT_PYTHON=python npx playwright test
```
`BT_PYTHON` selects the interpreter. Ports default to 8600/8610/8620 (`BT_FRONT_PORT`, `BT_API_PORT`, `BT_DASH_PORT`).
