#!/usr/bin/env python3
"""Convert local images (PNG/JPEG/WebP) to compact inline WebP Markdown data URIs.

DocPlane stores page Markdown in PostgreSQL and renders it directly without a
separate binary attachment store. Embedding compact WebP data URIs
(``![alt](data:image/webp;base64,...)``) keeps diagrams and annotated photos
self-contained inside the revision-bound page history.

Subcommands
-----------
  snippet  Convert one image to a Markdown ``![alt](data:image/webp;base64,...)``
           line (stdout, ``-o FILE``, or ``--copy`` to clipboard).
  inline   Rewrite local image references in a Markdown file into inline WebP
           data URIs. Dry-run by default; pass ``--write``, ``-o FILE``, or
           ``--copy`` to emit output.
  publish  Inline local images in a Markdown file and publish the resulting
           content to an existing DocPlane page via ``POST /api/v1/pages/{id}/replace``
           using ``expected_revision`` and ``Idempotency-Key``. Dry-run by default;
           pass ``--apply`` to mutate. Token is resolved exclusively through
           ``scripts/secret_source.py`` (``DOCPLANE_TOKEN_FILE`` / ``DOCPLANE_TOKEN``).

Encoders
--------
Auto-detected in order: ``cwebp`` (libwebp CLI), ``Pillow`` (Python), ``ffmpeg``,
or ``passthrough`` when the source is already a WebP image that does not need
resizing. Never upscales images narrower than ``--max-width``.

Exit codes
----------
  0  success
  1  operational failure (size cap exceeded, missing image, stale revision, API error)
  2  usage, validation, or missing-encoder error
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


DEFAULT_MAX_WIDTH = 1200
DEFAULT_QUALITY = 82
DEFAULT_MAX_BYTES = 250_000
DEFAULT_TIMEOUT_SECONDS = 180

SUPPORTED_ENCODERS = ("auto", "cwebp", "pillow", "ffmpeg", "passthrough")

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
# Matches ![alt](target) or ![alt](target "title") without crossing newlines.
# Supports optional angle brackets around paths with spaces: ![alt](<my file.png>)
_IMAGE_RE = re.compile(
    r"!\[(?P<alt>(?:\\.|[^\]\n])*)\]\("
    r"(?P<target><[^>\n]+>|[^\s)\n]+)"
    r'(?P<title>[ \t]+(?:"[^"\n]*"|\'[^\'\n]*\'))?'
    r"\)"
)
_EXTERNAL_PREFIXES = ("http://", "https://", "data:", "mailto:", "#")


class EmbedError(RuntimeError):
    """Operational failure (exit 1)."""


class UsageError(ValueError):
    """Invalid input or missing encoder (exit 2)."""


@dataclass(frozen=True)
class EncodedImage:
    source: str
    alt: str
    encoder: str
    source_bytes: int
    webp_bytes: int
    base64_chars: int
    source_width: Optional[int]
    source_height: Optional[int]
    output_width: Optional[int]
    output_height: Optional[int]
    data_uri: str

    def markdown(self, title: str = "") -> str:
        safe_alt = sanitize_alt_text(self.alt)
        if title:
            return f"![{safe_alt}]({self.data_uri}{title})"
        return f"![{safe_alt}]({self.data_uri})"

    def summary_dict(self) -> dict:
        data = asdict(self)
        data.pop("data_uri", None)
        return data


def sanitize_alt_text(text: str) -> str:
    """Keep Markdown alt text single-line and bracket-safe."""
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    cleaned = cleaned.replace("\\[", "[").replace("\\]", "]")
    return cleaned.replace("[", "\\[").replace("]", "\\]")


def default_alt_from_path(path: Path) -> str:
    stem = re.sub(r"[_\-]+", " ", path.stem).strip()
    return stem or "image"


def is_webp_bytes(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def read_image_dimensions(data: bytes) -> tuple[Optional[int], Optional[int]]:
    """Parse (width, height) from PNG, JPEG, or WebP headers using stdlib only."""
    # PNG: 8-byte signature + IHDR chunk (width, height big-endian uint32 at offset 16..24)
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return w, h

    # WebP: RIFF....WEBP followed by VP8X / VP8L / VP8
    if is_webp_bytes(data) and len(data) >= 25:
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return w, h
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return w, h
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return w, h

    # JPEG: SOI (FFD8), then walk markers until SOF0..SOF3/SOF5..SOF7/SOF9..SOF11/SOF13..SOF15
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3,
            0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB,
            0xCD, 0xCE, 0xCF,
        }
        while i + 3 < n:
            if data[i] != 0xFF:
                break
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in sof_markers and seg_len >= 7:
                h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                return w, h
            i += seg_len

    return None, None


def _pillow_has_webp() -> bool:
    try:
        from PIL import features  # type: ignore[import-not-found]
        return bool(features.check("webp"))
    except Exception:
        return False


def detect_encoder(
    requested: str,
    src_is_webp: bool,
    needs_resize: bool,
    *,
    which: Callable[[str], Optional[str]] = shutil.which,
    pillow_available: Optional[Callable[[], bool]] = None,
) -> str:
    if requested not in SUPPORTED_ENCODERS:
        raise UsageError(
            f"unsupported encoder {requested!r}; choose from {', '.join(SUPPORTED_ENCODERS)}"
        )

    has_pillow = pillow_available if pillow_available is not None else _pillow_has_webp

    if requested == "passthrough":
        if not src_is_webp:
            raise UsageError("passthrough encoder requires a WebP input image")
        if needs_resize:
            raise UsageError(
                "passthrough encoder cannot resize; pass --max-width 0 or use cwebp/pillow/ffmpeg"
            )
        return "passthrough"

    if requested == "cwebp":
        if not which("cwebp"):
            raise UsageError("cwebp not found on PATH (install libwebp, e.g. brew/apt install webp)")
        return "cwebp"

    if requested == "pillow":
        if not has_pillow():
            raise UsageError("Pillow with WebP support is not available (pip install pillow)")
        return "pillow"

    if requested == "ffmpeg":
        if not which("ffmpeg"):
            raise UsageError("ffmpeg not found on PATH")
        return "ffmpeg"

    # auto mode
    if which("cwebp"):
        return "cwebp"
    if has_pillow():
        return "pillow"
    if which("ffmpeg"):
        return "ffmpeg"
    if src_is_webp and not needs_resize:
        return "passthrough"

    raise UsageError(
        "no WebP encoder found (checked cwebp, Pillow, ffmpeg). "
        "Install libwebp ('brew install webp' or 'apt install webp') or Pillow ('pip install pillow')."
    )


def _encode_cwebp(
    src_path: Path,
    quality: int,
    resize_width: Optional[int],
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> bytes:
    with tempfile.TemporaryDirectory(prefix="docplane-webp-") as tmp:
        out_path = Path(tmp) / "out.webp"
        cmd = ["cwebp", "-quiet", "-q", str(quality), "-m", "6"]
        if resize_width:
            cmd.extend(["-resize", str(resize_width), "0"])
        cmd.extend([str(src_path), "-o", str(out_path)])
        proc = run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise EmbedError(f"cwebp failed (rc={proc.returncode}): {detail or 'no output'}")
        return out_path.read_bytes()


def _encode_pillow(src_path: Path, quality: int, resize_width: Optional[int]) -> bytes:
    import io
    from PIL import Image  # type: ignore[import-not-found]

    with Image.open(src_path) as img:
        if resize_width and img.width > resize_width:
            new_height = max(1, round(img.height * (resize_width / img.width)))
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            img = img.resize((resize_width, new_height), resample)
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=quality, method=6)
        return buf.getvalue()


def _encode_ffmpeg(
    src_path: Path,
    quality: int,
    resize_width: Optional[int],
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> bytes:
    with tempfile.TemporaryDirectory(prefix="docplane-webp-") as tmp:
        out_path = Path(tmp) / "out.webp"
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src_path)]
        if resize_width:
            cmd.extend(["-vf", f"scale='min({resize_width},iw)':-2"])
        cmd.extend(["-c:v", "libwebp", "-quality", str(quality), str(out_path)])
        proc = run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise EmbedError(f"ffmpeg failed (rc={proc.returncode}): {detail or 'no output'}")
        return out_path.read_bytes()


def encode_image_to_webp(
    src_path: Path,
    *,
    alt: Optional[str] = None,
    max_width: int = DEFAULT_MAX_WIDTH,
    quality: int = DEFAULT_QUALITY,
    max_bytes: int = DEFAULT_MAX_BYTES,
    encoder: str = "auto",
    which: Callable[[str], Optional[str]] = shutil.which,
    pillow_available: Optional[Callable[[], bool]] = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> EncodedImage:
    """Convert ``src_path`` to WebP bytes and wrap in a Markdown-ready data URI."""
    if not (1 <= quality <= 100):
        raise UsageError(f"--quality must be between 1 and 100 (got {quality})")
    if max_width < 0:
        raise UsageError(f"--max-width must be >= 0 (got {max_width})")
    if max_bytes < 0:
        raise UsageError(f"--max-bytes must be >= 0 (got {max_bytes})")

    if not src_path.is_file():
        raise EmbedError(f"image file not found: {src_path}")

    raw = src_path.read_bytes()
    if not raw:
        raise EmbedError(f"image file is empty: {src_path}")

    src_w, src_h = read_image_dimensions(raw)
    src_is_webp = is_webp_bytes(raw)
    # Never upscale: resize only when max_width > 0 and source is wider (or width unknown for non-webp)
    if max_width == 0:
        resize_width = None
    elif src_w is not None:
        resize_width = max_width if src_w > max_width else None
    else:
        resize_width = max_width

    chosen = detect_encoder(
        encoder,
        src_is_webp=src_is_webp,
        needs_resize=resize_width is not None,
        which=which,
        pillow_available=pillow_available,
    )

    if chosen == "passthrough":
        webp_bytes = raw
    elif chosen == "cwebp":
        webp_bytes = _encode_cwebp(src_path, quality, resize_width, run=run)
    elif chosen == "pillow":
        webp_bytes = _encode_pillow(src_path, quality, resize_width)
    elif chosen == "ffmpeg":
        webp_bytes = _encode_ffmpeg(src_path, quality, resize_width, run=run)
    else:  # pragma: no cover - guarded by detect_encoder
        raise UsageError(f"unsupported encoder {chosen!r}")

    if not is_webp_bytes(webp_bytes):
        raise EmbedError(f"encoder {chosen!r} did not produce valid WebP data for {src_path}")

    if max_bytes > 0 and len(webp_bytes) > max_bytes:
        raise EmbedError(
            f"{src_path} encoded to {len(webp_bytes)} bytes, exceeding --max-bytes {max_bytes}. "
            f"Lower --quality or --max-width, or raise --max-bytes."
        )

    out_w, out_h = read_image_dimensions(webp_bytes)
    b64 = base64.b64encode(webp_bytes).decode("ascii")
    data_uri = f"data:image/webp;base64,{b64}"

    return EncodedImage(
        source=str(src_path),
        alt=alt if alt is not None else default_alt_from_path(src_path),
        encoder=chosen,
        source_bytes=len(raw),
        webp_bytes=len(webp_bytes),
        base64_chars=len(b64),
        source_width=src_w,
        source_height=src_h,
        output_width=out_w,
        output_height=out_h,
        data_uri=data_uri,
    )


def _is_external_target(target: str) -> bool:
    lower = target.lower()
    return any(lower.startswith(prefix) for prefix in _EXTERNAL_PREFIXES)


def _unwrap_target(raw_target: str) -> str:
    if raw_target.startswith("<") and raw_target.endswith(">"):
        return raw_target[1:-1]
    return raw_target


def inline_markdown_images(
    markdown: str,
    *,
    base_dir: Path,
    max_width: int = DEFAULT_MAX_WIDTH,
    quality: int = DEFAULT_QUALITY,
    max_bytes: int = DEFAULT_MAX_BYTES,
    encoder: str = "auto",
    ignore_missing: bool = False,
    encode_fn: Optional[Callable[..., EncodedImage]] = None,
) -> tuple[str, list[EncodedImage], list[str]]:
    """Replace local Markdown image links with inline WebP data URIs.

    Skips fenced code blocks (````` ``` ````` and ``~~~``) and external/data URIs.
    Returns ``(rewritten_markdown, embedded_items, skipped_missing_paths)``.
    """
    embedded: list[EncodedImage] = []
    skipped_missing: list[str] = []
    cache: dict[Path, EncodedImage] = {}

    out_lines: list[str] = []
    fence_char: Optional[str] = None
    fence_len = 0

    for line in markdown.splitlines(keepends=True):
        m_fence = _FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and line[m_fence.end():].strip() == "":
                fence_char = None
                fence_len = 0
            out_lines.append(line)
            continue

        if fence_char is not None:
            out_lines.append(line)
            continue

        def _replace(match: re.Match[str]) -> str:
            alt = match.group("alt")
            raw_target = match.group("target")
            title = match.group("title") or ""
            target = _unwrap_target(raw_target)
            if _is_external_target(target):
                return match.group(0)

            resolved = (base_dir / target).resolve()
            if not resolved.is_file():
                if ignore_missing:
                    skipped_missing.append(target)
                    return match.group(0)
                raise EmbedError(f"referenced local image not found: {target} (resolved {resolved})")

            cached = cache.get(resolved)
            if cached is None:
                _enc = encode_fn if encode_fn is not None else encode_image_to_webp
                cached = _enc(
                    resolved,
                    alt=alt,
                    max_width=max_width,
                    quality=quality,
                    max_bytes=max_bytes,
                    encoder=encoder,
                )
                cache[resolved] = cached
            item = EncodedImage(
                source=cached.source,
                alt=alt,
                encoder=cached.encoder,
                source_bytes=cached.source_bytes,
                webp_bytes=cached.webp_bytes,
                base64_chars=cached.base64_chars,
                source_width=cached.source_width,
                source_height=cached.source_height,
                output_width=cached.output_width,
                output_height=cached.output_height,
                data_uri=cached.data_uri,
            )
            embedded.append(item)
            return item.markdown(title=title)

        out_lines.append(_IMAGE_RE.sub(_replace, line))

    return "".join(out_lines), embedded, skipped_missing


def copy_to_clipboard(
    text: str,
    *,
    which: Callable[[str], Optional[str]] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Copy ``text`` to the OS clipboard. Returns the clipboard command name used."""
    candidates = [
        ("pbcopy", ["pbcopy"]),
        ("wl-copy", ["wl-copy"]),
        ("xclip", ["xclip", "-selection", "clipboard"]),
        ("xsel", ["xsel", "--clipboard", "--input"]),
    ]
    for name, cmd in candidates:
        if which(name):
            proc = run(cmd, input=text, text=True, capture_output=True, check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or "").strip()
                raise EmbedError(f"clipboard command {name!r} failed (rc={proc.returncode}): {detail}")
            return name
    raise UsageError("no clipboard utility found (checked pbcopy, wl-copy, xclip, xsel)")


def _atomic_write_text(path: Path, content: str) -> None:
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _build_ssl_context(ca_file: Optional[str]) -> ssl.SSLContext:
    if ca_file:
        ca_path = Path(ca_file)
        if not ca_path.is_file():
            raise UsageError(f"--ca-file does not exist: {ca_file}")
        return ssl.create_default_context(cafile=str(ca_path))
    env_ca = os.environ.get("SSL_CERT_FILE", "").strip()
    if env_ca:
        return ssl.create_default_context(cafile=env_ca)
    return ssl.create_default_context()


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    body: Optional[dict] = None,
    idempotency_key: Optional[str] = None,
    ssl_context: Optional[ssl.SSLContext] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[int, dict]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    payload: Optional[bytes] = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    req = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, context=ssl_context, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(err_body)
        except json.JSONDecodeError:
            parsed = {"detail": err_body[:400]}
        code = parsed.get("error_code") or parsed.get("code") or ""
        msg = parsed.get("message") or parsed.get("detail") or err_body[:300]
        raise EmbedError(f"HTTP {exc.code} {code} on {method} {url}: {msg}".strip()) from exc
    except urllib.error.URLError as exc:
        raise EmbedError(f"request failed for {method} {url}: {exc.reason}") from exc


def publish_markdown_page(
    *,
    base_url: str,
    page_path: str,
    content: str,
    purpose: str,
    apply: bool,
    token: str,
    ca_file: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    http_json: Optional[Callable[..., tuple[int, dict]]] = None,
) -> dict:
    """Resolve ``page_path`` on DocPlane and optionally replace it bound to its current revision."""
    requester = http_json if http_json is not None else _http_json
    root = base_url.rstrip("/")
    ctx = _build_ssl_context(ca_file)

    resolve_url = f"{root}/api/v1/resolve?{urllib.parse.urlencode({'path': page_path})}"
    _, resolved = requester("GET", resolve_url, token=token, ssl_context=ctx, timeout=timeout)
    resource_id = resolved.get("resource_id")
    if not resource_id:
        raise EmbedError(f"could not resolve page {page_path!r}: missing resource_id")

    edit_url = f"{root}/api/v1/pages/{urllib.parse.quote(str(resource_id), safe='')}" "?view=edit_context"
    _, edit_ctx = requester("GET", edit_url, token=token, ssl_context=ctx, timeout=timeout)
    expected_revision = edit_ctx.get("revision") or (edit_ctx.get("page") or {}).get("revision")
    if not expected_revision:
        raise EmbedError(f"could not determine current revision for {page_path!r} ({resource_id})")

    idem_key = idempotency_key or str(uuid.uuid4())
    receipt = {
        "mode": "apply" if apply else "dry_run",
        "page_path": page_path,
        "resource_id": resource_id,
        "expected_revision": expected_revision,
        "content_bytes": len(content.encode("utf-8")),
        "idempotency_key": idem_key,
    }
    if not apply:
        return receipt

    replace_url = f"{root}/api/v1/pages/{urllib.parse.quote(str(resource_id), safe='')}/replace"
    _, result = requester(
        "POST",
        replace_url,
        token=token,
        body={
            "expected_revision": expected_revision,
            "content": content,
            "purpose": purpose,
        },
        idempotency_key=idem_key,
        ssl_context=ctx,
        timeout=timeout,
    )
    receipt["result"] = result
    return receipt


def _add_encoding_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-width",
        type=int,
        default=DEFAULT_MAX_WIDTH,
        help=f"Max width in pixels without upscaling; 0 keeps original (default: {DEFAULT_MAX_WIDTH}).",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=DEFAULT_QUALITY,
        help=f"WebP quality 1..100 (default: {DEFAULT_QUALITY}).",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Fail if encoded WebP exceeds this size in bytes; 0 disables cap (default: {DEFAULT_MAX_BYTES}).",
    )
    parser.add_argument(
        "--encoder",
        choices=SUPPORTED_ENCODERS,
        default="auto",
        help="WebP encoder backend (default: auto).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON summary to stdout.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="embed_image.py",
        description="Convert local images to compact inline WebP Markdown data URIs for DocPlane.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_snip = sub.add_parser("snippet", help="Convert a single image to a Markdown inline WebP snippet.")
    p_snip.add_argument("image", type=Path, help="Path to source image (PNG, JPEG, or WebP).")
    p_snip.add_argument("--alt", default=None, help="Markdown alt text (default: derived from filename).")
    p_snip.add_argument("-o", "--output", type=Path, default=None, help="Write Markdown snippet to file.")
    p_snip.add_argument("--copy", action="store_true", help="Copy Markdown snippet to OS clipboard.")
    _add_encoding_args(p_snip)

    p_inl = sub.add_parser("inline", help="Inline local image links inside a Markdown file (dry-run by default).")
    p_inl.add_argument("markdown", type=Path, help="Markdown file to scan and rewrite.")
    p_inl.add_argument("--base-dir", type=Path, default=None, help="Base directory for relative image paths.")
    p_inl.add_argument("--write", action="store_true", help="Rewrite the Markdown file atomically in place.")
    p_inl.add_argument("-o", "--output", type=Path, default=None, help="Write rewritten Markdown to a new file.")
    p_inl.add_argument("--copy", action="store_true", help="Copy rewritten Markdown to OS clipboard.")
    p_inl.add_argument(
        "--ignore-missing",
        action="store_true",
        help="Leave missing local image links untouched instead of failing.",
    )
    _add_encoding_args(p_inl)

    p_pub = sub.add_parser(
        "publish",
        help="Inline local images and replace an existing DocPlane page (dry-run by default; requires --apply).",
    )
    p_pub.add_argument("markdown", type=Path, help="Local Markdown file to inline and publish.")
    p_pub.add_argument("--url", required=True, help="DocPlane base URL (e.g. https://docs.example.internal).")
    p_pub.add_argument("--page", required=True, help="Canonical DocPlane page path (e.g. reference/board.md).")
    p_pub.add_argument("--purpose", required=True, help="Audit purpose recorded with the replacement.")
    p_pub.add_argument("--base-dir", type=Path, default=None, help="Base directory for relative image paths.")
    p_pub.add_argument("--ca-file", default=None, help="Optional CA bundle file for HTTPS verification.")
    p_pub.add_argument("--idempotency-key", default=None, help="Optional explicit Idempotency-Key UUID.")
    p_pub.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="HTTP timeout in seconds.")
    p_pub.add_argument("--ignore-missing", action="store_true", help="Leave missing local image links untouched.")
    p_pub.add_argument("--apply", action="store_true", help="Actually publish the replacement (default is dry-run).")
    _add_encoding_args(p_pub)

    return parser


def _cmd_snippet(args: argparse.Namespace) -> int:
    item = encode_image_to_webp(
        args.image,
        alt=args.alt,
        max_width=args.max_width,
        quality=args.quality,
        max_bytes=args.max_bytes,
        encoder=args.encoder,
    )
    md = item.markdown() + "\n"
    if args.output:
        _atomic_write_text(args.output, md)
    clipboard_used = copy_to_clipboard(md) if args.copy else None

    if args.json:
        receipt = item.summary_dict()
        receipt["output"] = str(args.output) if args.output else None
        receipt["clipboard"] = clipboard_used
        receipt["markdown_bytes"] = len(md.encode("utf-8"))
        print(json.dumps(receipt, indent=2))
    else:
        if not args.output and not args.copy:
            sys.stdout.write(md)
        dims = (
            f"{item.source_width}x{item.source_height} -> {item.output_width}x{item.output_height}"
            if item.source_width and item.output_width
            else "dimensions unknown"
        )
        extra = f" (copied via {clipboard_used})" if clipboard_used else ""
        if args.output:
            extra += f" (wrote {args.output})"
        print(
            f"[embed_image] {args.image.name}: {item.source_bytes}B -> {item.webp_bytes}B WebP "
            f"({item.base64_chars} b64 chars, {dims}, encoder={item.encoder}){extra}",
            file=sys.stderr,
        )
    return 0


def _cmd_inline(args: argparse.Namespace) -> int:
    if args.write and args.output:
        raise UsageError("use either --write (in-place) or -o/--output, not both")
    if not args.markdown.is_file():
        raise EmbedError(f"Markdown file not found: {args.markdown}")

    base_dir = args.base_dir if args.base_dir is not None else args.markdown.parent
    original = args.markdown.read_text(encoding="utf-8")
    rewritten, embedded, skipped = inline_markdown_images(
        original,
        base_dir=base_dir,
        max_width=args.max_width,
        quality=args.quality,
        max_bytes=args.max_bytes,
        encoder=args.encoder,
        ignore_missing=args.ignore_missing,
    )

    mutated_target: Optional[str] = None
    if args.write:
        _atomic_write_text(args.markdown, rewritten)
        mutated_target = str(args.markdown)
    elif args.output:
        _atomic_write_text(args.output, rewritten)
        mutated_target = str(args.output)

    clipboard_used = copy_to_clipboard(rewritten) if args.copy else None
    mode = "write" if (args.write or args.output) else ("copy" if args.copy else "dry_run")

    receipt = {
        "mode": mode,
        "source": str(args.markdown),
        "output": mutated_target,
        "clipboard": clipboard_used,
        "images_inlined": len(embedded),
        "images_skipped_missing": skipped,
        "original_bytes": len(original.encode("utf-8")),
        "rewritten_bytes": len(rewritten.encode("utf-8")),
        "items": [item.summary_dict() for item in embedded],
    }

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(
            f"[embed_image] {mode}: {len(embedded)} image(s) inlined, "
            f"{receipt['original_bytes']}B -> {receipt['rewritten_bytes']}B",
            file=sys.stderr,
        )
        for item in embedded:
            print(
                f"  - {item.source}: {item.source_bytes}B -> {item.webp_bytes}B WebP ({item.encoder})",
                file=sys.stderr,
            )
        if skipped:
            print(f"  skipped missing: {', '.join(skipped)}", file=sys.stderr)
        if clipboard_used:
            print(f"  copied to clipboard via {clipboard_used}", file=sys.stderr)
        if mutated_target:
            print(f"  wrote {mutated_target}", file=sys.stderr)
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    if not args.markdown.is_file():
        raise EmbedError(f"Markdown file not found: {args.markdown}")

    from scripts.secret_source import SecretSourceError, read_secret

    try:
        token = read_secret("DOCPLANE_TOKEN")
    except SecretSourceError as exc:
        raise EmbedError(str(exc)) from exc

    base_dir = args.base_dir if args.base_dir is not None else args.markdown.parent
    original = args.markdown.read_text(encoding="utf-8")
    rewritten, embedded, skipped = inline_markdown_images(
        original,
        base_dir=base_dir,
        max_width=args.max_width,
        quality=args.quality,
        max_bytes=args.max_bytes,
        encoder=args.encoder,
        ignore_missing=args.ignore_missing,
    )

    pub = publish_markdown_page(
        base_url=args.url,
        page_path=args.page,
        content=rewritten,
        purpose=args.purpose,
        apply=args.apply,
        token=token,
        ca_file=args.ca_file,
        idempotency_key=args.idempotency_key,
        timeout=args.timeout,
    )
    pub["images_inlined"] = len(embedded)
    pub["images_skipped_missing"] = skipped
    pub["items"] = [item.summary_dict() for item in embedded]

    if args.json:
        print(json.dumps(pub, indent=2))
    else:
        print(
            f"[embed_image] publish ({pub['mode']}): page={args.page} "
            f"resource_id={pub['resource_id']} expected_revision={pub['expected_revision']} "
            f"images={len(embedded)} bytes={pub['content_bytes']}",
            file=sys.stderr,
        )
        if not args.apply:
            print("  dry-run only; pass --apply to publish.", file=sys.stderr)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "snippet":
            return _cmd_snippet(args)
        if args.command == "inline":
            return _cmd_inline(args)
        if args.command == "publish":
            return _cmd_publish(args)
        raise UsageError(f"unknown command: {args.command}")
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except EmbedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
