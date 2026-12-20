# Inline Image Embedding (`scripts/embed_image.py`)

DocPlane stores authored page Markdown in PostgreSQL and publishes a self-contained
rendered site with no separate binary attachment store. To keep annotated hardware
photos, screenshots, and schematics inside the same revision-bound page history,
`scripts/embed_image.py` converts local PNG, JPEG, or WebP files into compact inline
WebP data URIs (`![alt](data:image/webp;base64,...)`).

## Prerequisites

The script uses the Python 3.11+ standard library and auto-detects any available WebP
encoder in order:

1. `cwebp` (`brew install webp` / `apt install webp`) — recommended
2. `Pillow` (`pip install pillow`)
3. `ffmpeg`
4. `passthrough` — accepts an existing `.webp` image without re-encoding when no
   resize is required

Images narrower than `--max-width` (default `1200` px) are never upscaled. By default
the script refuses any encoded WebP larger than `--max-bytes` (`250000` bytes) so an
oversized image cannot bloat a page by accident.

## Usage

### 1. Generate a single Markdown snippet

```bash
# Print ![alt](data:image/webp;base64,...) to stdout
python3 scripts/embed_image.py snippet board.png --alt "Annotated board"

# Copy directly to the OS clipboard (pbcopy / wl-copy / xclip / xsel)
python3 scripts/embed_image.py snippet board.png --alt "Annotated board" --copy
```

### 2. Rewrite local image links inside a Markdown file

```bash
# Dry-run (default): reports every local image and its WebP size without editing
python3 scripts/embed_image.py inline page.md

# Write to a new file or copy straight to clipboard for the DocPlane dashboard
python3 scripts/embed_image.py inline page.md -o page-inlined.md
python3 scripts/embed_image.py inline page.md --copy

# Update the Markdown file atomically in place
python3 scripts/embed_image.py inline page.md --write
```

The Markdown scanner leaves non-image and remote constructs untouched:
- fenced code blocks (```` ``` ```` and `~~~`) and indented code blocks;
- single- and multi-backtick CommonMark inline code spans;
- backslash-escaped image syntax (`\![alt](...)`, `![alt]\(...)`);
- single- and multi-line HTML comments (`<!-- ... -->`);
- protocol-relative URLs (`//...`), external URI schemes (`http://`, `https://`, `data:`, etc.), and fragment links (`#...`).

Balanced parentheses in local paths (e.g. `board_(v2).png`), angle-bracketed paths
(`<dir/my photo.png>`), optional image titles, and images wrapped inside links
(`[![thumb](thumb.png)](https://example.com)`) are supported. Missing local image
targets fail closed unless `--ignore-missing` is explicitly passed.

### 3. Publish directly to an existing DocPlane page (revision-bound)

The `publish` subcommand resolves the target page via `GET /api/v1/resolve?path=...`
(requiring a unique match) and replaces it via `POST /api/v1/pages/{resource_id}/replace`
with an explicit `expected_revision` and `Idempotency-Key`.

- **Revision binding:** Dry-run preview fetches `GET /api/v1/pages/{resource_id}?view=edit_context`
  and prints `current_revision` and `current_version`. Applying a write (`--apply`)
  **requires `--expected-revision <rev>`** from that preview or the author's original
  read; the CLI never fetches and silently substitutes the latest revision. If another
  writer updated the page concurrently, DocPlane returns `409` (`PAGE_REVISION_STALE`)
  and the concurrent revision is left untouched.
- **Redirect refusal:** Authenticated API requests refuse all HTTP `3xx` redirects so
  bearer credentials can never be forwarded to another origin.
- **Secret handling:** The contributor token is resolved exclusively through
  `scripts/secret_source.py` (`DOCPLANE_TOKEN_FILE` preferred; never passed in argv).

```bash
export DOCPLANE_TOKEN_FILE=/run/secrets/docplane-contributor-token

# Step 1 — Dry-run preview: resolves resource_id and current_revision without writing
python3 scripts/embed_image.py publish page.md \
  --url https://docs.example.internal \
  --page reference/board.md \
  --purpose "Embed annotated board photo"

# Step 2 — Apply bound to the exact revision observed in step 1 (or your original read)
python3 scripts/embed_image.py publish page.md \
  --url https://docs.example.internal \
  --page reference/board.md \
  --purpose "Embed annotated board photo" \
  --expected-revision <revision-from-preview> \
  --apply
```
