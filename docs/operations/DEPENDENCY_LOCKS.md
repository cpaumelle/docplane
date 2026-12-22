# Dependency locks for the API and MCP images

Both service images install exactly the dependency set that production accepted. A rebuild can no longer pull in newer
transitive packages by itself.

## What is locked

| Service | Direct dependencies | Exact lock | Base image |
|---|---|---|---|
| docs-api | `docs-api/requirements.txt` | `docs-api/constraints.txt` | `python:3.11-slim` |
| docs-mcp | `mcp/requirements.txt` | `mcp/constraints.txt` | `python:3.12-slim` |

- `requirements.txt` states what the service needs directly. It stays human-readable.
- `constraints.txt` holds every installed distribution at its exact version, transitive ones included. It was taken from the
  installed packages of the running, accepted images, not resolved from a package index.
- `pip`, `setuptools` and `wheel` come from the base image and are not part of the lock.
- Test-only packages (pytest, and the older `httpx` that the FastAPI test client needs) are installed by CI after the
  runtime install. They are never part of a lock and never change what an image contains.

## What enforces it

1. **Docker build.** Each Dockerfile installs with `-r requirements.txt -c constraints.txt`, then compares the installed set
   with the lock and fails the build on any missing, extra or different package.
2. **Dependency-lock workflow.** On the service's own Python it installs the lock, runs `pip check`, compares the installed
   set (`scripts/dev/check_dependency_lock.py`) and renders a representative page with the site's MkDocs configuration
   (`scripts/dev/mkdocs_render_probe.py`: mermaid fence, details, tabbed, admonition, table, code, toc).
3. **Offline test** `docs-api/tests/test_dependency_locks.py`: every pin is exact and unique, every direct dependency is locked inside its
   declared range, and both Dockerfiles apply the constraints and verify the result.

## Updating a dependency (deliberate only)

1. Say why: a security fix, a required feature, or an end-of-life. Record it in WORK.
2. Change the direct declaration in `requirements.txt` if the range or pin changes.
3. Regenerate the lock on the service's Python, in a clean environment: install the requirements without the constraints,
   run `pip list --format=freeze`, drop `pip`, `setuptools` and `wheel`, and replace the pins in `constraints.txt`
   (keep the header comment, updating its source line).
4. Review the diff package by package. A major version of anything that renders output (pymdown-extensions, mkdocs-material,
   Markdown) or serves requests (fastapi, starlette, mcp, uvicorn) needs its own note and a rendering or acceptance check.
5. Build the image, compare its inventory with the running one, run `pip check`, the render probe and the acceptance tests.
6. Merge, then deploy as a normal release. The accepted production baseline moves only after the release is verified.

Never edit one pin to make a CI job pass without recording the change as a dependency update.

## Known residual drift

The base images are floating tags (`python:3.11-slim`, `python:3.12-slim`). Their Python patch release, Debian packages and the
bundled `pip` can differ between rebuilds. They are outside the lock by design; pinning base-image digests is a separate decision.
