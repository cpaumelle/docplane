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

External URLs (`http://`, `https://`, `data:`) and links inside fenced code blocks
(```` ``` ```` and `~~~`) are left untouched. Missing local image targets fail closed
unless `--ignore-missing` is explicitly passed.

### 3. Publish directly to an existing DocPlane page (revision-bound)

The `publish` subcommand resolves the page's current `resource_id` and `revision`,
inlines local images in memory, and replaces the page via
`POST /api/v1/pages/{resource_id}/replace` with `expected_revision` and a fresh
`Idempotency-Key`. The contributor token is resolved exclusively through
`scripts/secret_source.py` (`DOCPLANE_TOKEN_FILE` preferred; never passed in argv).

```bash
export DOCPLANE_TOKEN_FILE=/run/secrets/docplane-contributor-token

# Dry-run (default): resolves resource_id and expected_revision without writing
python3 scripts/embed_image.py publish page.md \
  --url https://docs.example.internal \
  --page reference/board.md \
  --purpose "Embed annotated board photo"

# Apply the replacement
python3 scripts/embed_image.py publish page.md \
  --url https://docs.example.internal \
  --page reference/board.md \
  --purpose "Embed annotated board photo" \
  --apply
```
