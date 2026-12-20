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
           content to an existing DocPlane page via
           ``POST /api/v1/pages/{resource_id}/replace``. Dry-run by default:
           resolves the page and displays ``resource_id`` and ``current_revision``.
           Passing ``--apply`` REQUIRES an explicit ``--expected-revision``
           (from the preview or the author's original read) and never silently
           substitutes the latest revision. All authenticated API calls refuse
           HTTP redirects to prevent cross-origin bearer forwarding. Token is
           resolved exclusively through ``scripts/secret_source.py``
           (``DOCPLANE_TOKEN_FILE`` / ``DOCPLANE_TOKEN``).

Encoders
--------
Auto-detected in order: ``cwebp`` (libwebp CLI), ``Pillow`` (Python), ``ffmpeg``,
or ``passthrough`` when the source is already a WebP image that does not need
resizing. Never upscales images narrower than ``--max-width``.

Exit codes
----------
  0  success
  1  operational failure (size cap exceeded, missing image, stale revision,
     redirect refused, API error)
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
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:")
_LIST_ITEM_RE = re.compile(r"^[ ]*(?:[-+*]|\d+[.)])[ \t]")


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

    # JPEG: SOI (FFD8), walk markers until SOF0..SOF3/SOF5..SOF7/SOF9..SOF11/SOF13..SOF15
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
    # Never upscale: resize only when max_width > 0 and source is wider (or width unknown)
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
    """Return True for protocol-relative URLs, URI schemes, and fragment-only links."""
    stripped = target.strip()
    if not stripped:
        return True
    if stripped.startswith("//") or stripped.startswith("#"):
        return True
    # Any RFC 3986 scheme of length >= 2 (http:, https:, data:, mailto:, ftp:, docplane:, ...)
    # Single-letter prefixes (e.g. C:\...) are not treated as URL schemes.
    if _URI_SCHEME_RE.match(stripped):
        return True
    return False


def _is_escaped(text: str, pos: int) -> bool:
    """Return True if the character at ``pos`` is preceded by an odd run of backslashes."""
    backslashes = 0
    k = pos - 1
    while k >= 0 and text[k] == "\\":
        backslashes += 1
        k -= 1
    return (backslashes % 2) == 1


def _find_closing_backticks(text: str, start: int, tick_len: int) -> Optional[int]:
    """Find the end index (exclusive) of a CommonMark inline code span opened with ``tick_len`` backticks."""
    n = len(text)
    i = start
    while i < n:
        if text[i] == "`":
            run_end = i
            while run_end < n and text[run_end] == "`":
                run_end += 1
            if (run_end - i) == tick_len:
                return run_end
            i = run_end
        else:
            i += 1
    return None


def _parse_inline_image(text: str, bang_pos: int) -> Optional[tuple[int, str, str, str]]:
    """Parse ``![alt](target [title])`` starting at ``bang_pos``.

    Returns ``(end_pos, alt, target, title_with_leading_space)`` or ``None`` if not a valid
    inline Markdown image construct. Handles escaped brackets, balanced parentheses in
    unquoted destinations, angle-bracketed destinations (spaces allowed), and optional
    double-quoted, single-quoted, or parenthesised titles.
    """
    n = len(text)
    if bang_pos + 1 >= n or text[bang_pos] != "!" or text[bang_pos + 1] != "[":
        return None
    if _is_escaped(text, bang_pos):
        return None

    # Parse alt text up to matching unescaped ']' (supporting nested [...] and inline code spans)
    i = bang_pos + 2
    bracket_depth = 1
    while i < n and bracket_depth > 0:
        ch = text[i]
        if ch == "\n":
            return None
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            tick_end = i
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            closed = _find_closing_backticks(text, tick_end, tick_end - i)
            i = closed if closed is not None else tick_end
            continue
        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
            if bracket_depth == 0:
                break
        i += 1
    if bracket_depth != 0:
        return None

    alt = text[bang_pos + 2 : i]
    close_bracket = i
    # Inline image requires '(' immediately following ']' (unescaped)
    if close_bracket + 1 >= n or text[close_bracket + 1] != "(":
        return None

    j = close_bracket + 2
    # Skip optional horizontal whitespace after '('
    while j < n and text[j] in (" ", "\t"):
        j += 1
    if j >= n or text[j] == "\n":
        return None

    # Parse destination: either <...> or bare token with balanced parentheses
    if text[j] == "<":
        dest_start = j + 1
        j = dest_start
        while j < n and text[j] not in (">", "\n"):
            if text[j] == "\\" and j + 1 < n:
                j += 2
                continue
            j += 1
        if j >= n or text[j] != ">":
            return None
        target = text[dest_start:j]
        j += 1
    else:
        dest_start = j
        paren_depth = 0
        while j < n:
            ch = text[j]
            if ch in (" ", "\t", "\n", "\r"):
                break
            if ch == "\\" and j + 1 < n:
                j += 2
                continue
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth == 0:
                    break
                paren_depth -= 1
            j += 1
        if paren_depth != 0 or j == dest_start:
            return None
        target = text[dest_start:j]

    # Optional whitespace + optional title before closing ')'
    ws_start = j
    while j < n and text[j] in (" ", "\t"):
        j += 1
    if j >= n:
        return None

    title = ""
    if text[j] != ")":
        if j == ws_start:
            # No whitespace separating destination from trailing junk
            return None
        quote = text[j]
        if quote not in ('"', "'", "("):
            return None
        close_quote = ")" if quote == "(" else quote
        title_start = ws_start
        j += 1
        while j < n and text[j] != close_quote:
            if text[j] == "\n":
                return None
            if text[j] == "\\" and j + 1 < n:
                j += 2
                continue
            j += 1
        if j >= n or text[j] != close_quote:
            return None
        j += 1
        title = text[title_start:j]
        while j < n and text[j] in (" ", "\t"):
            j += 1

    if j >= n or text[j] != ")":
        return None

    return j + 1, alt, target, title


def _rewrite_paragraph_block(
    block: str,
    replace_image: Callable[[str, str, str, str], str],
) -> str:
    """Scan a non-code block, preserving inline code spans, HTML comments, and escapes."""
    out: list[str] = []
    n = len(block)
    i = 0
    while i < n:
        # HTML comment: <!-- ... -->
        if block.startswith("<!--", i) and not _is_escaped(block, i):
            end = block.find("-->", i + 4)
            if end != -1:
                out.append(block[i : end + 3])
                i = end + 3
                continue

        # CommonMark inline code span: N backticks closed by exact N backticks
        if block[i] == "`" and not _is_escaped(block, i):
            tick_end = i
            while tick_end < n and block[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            closed = _find_closing_backticks(block, tick_end, tick_len)
            if closed is not None:
                out.append(block[i:closed])
                i = closed
                continue
            # Unclosed backtick run is literal text
            out.append(block[i:tick_end])
            i = tick_end
            continue

        # Inline Markdown image: ![alt](target [title])
        if block[i] == "!":
            parsed = _parse_inline_image(block, i)
            if parsed is not None:
                end_pos, alt, target, title = parsed
                raw_match = block[i:end_pos]
                out.append(replace_image(raw_match, alt, target, title))
                i = end_pos
                continue

        out.append(block[i])
        i += 1
    return "".join(out)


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

    Preserves fenced code blocks (````` ``` ````` and ``~~~``), indented code blocks,
    CommonMark inline code spans (single- and multi-backtick, including across line
    breaks within a paragraph), HTML comments, backslash-escaped image syntax,
    protocol-relative URLs (``//...``), and external/data URI schemes.

    Returns ``(rewritten_markdown, embedded_items, skipped_missing_paths)``.
    """
    embedded: list[EncodedImage] = []
    skipped_missing: list[str] = []
    cache: dict[Path, EncodedImage] = {}
    _encode = encode_fn if encode_fn is not None else encode_image_to_webp

    def _replace(raw_match: str, alt: str, target: str, title: str) -> str:
        if _is_external_target(target):
            return raw_match

        resolved = (base_dir / target).resolve()
        if not resolved.is_file():
            if ignore_missing:
                skipped_missing.append(target)
                return raw_match
            raise EmbedError(f"referenced local image not found: {target} (resolved {resolved})")

        cached = cache.get(resolved)
        if cached is None:
            cached = _encode(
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

    out_chunks: list[str] = []
    para_lines: list[str] = []

    def _flush_para() -> None:
        if para_lines:
            out_chunks.append(_rewrite_paragraph_block("".join(para_lines), _replace))
            para_lines.clear()

    fence_char: Optional[str] = None
    fence_len = 0
    in_html_comment = False
    in_indented_code = False
    prev_was_blank = True

    for line in markdown.splitlines(keepends=True):
        # Continue fenced code block
        if fence_char is not None:
            out_chunks.append(line)
            m_close = _FENCE_RE.match(line)
            if (
                m_close
                and m_close.group(1)[0] == fence_char
                and len(m_close.group(1)) >= fence_len
                and line[m_close.end() :].strip() == ""
            ):
                fence_char = None
                fence_len = 0
                prev_was_blank = False
            continue

        # Continue multi-line HTML comment
        if in_html_comment:
            out_chunks.append(line)
            if "-->" in line:
                in_html_comment = False
                prev_was_blank = False
            continue

        is_blank = line.strip() == ""
        if is_blank:
            _flush_para()
            in_indented_code = False
            prev_was_blank = True
            out_chunks.append(line)
            continue

        # Start of fenced code block
        m_fence = _FENCE_RE.match(line)
        if m_fence:
            _flush_para()
            in_indented_code = False
            fence_char = m_fence.group(1)[0]
            fence_len = len(m_fence.group(1))
            prev_was_blank = False
            out_chunks.append(line)
            continue

        # Indented code block (4+ leading spaces or leading tab after blank line or previous indented code)
        is_indented = (line.startswith("    ") or line.startswith("\t")) and not _LIST_ITEM_RE.match(line)
        if (prev_was_blank or in_indented_code) and is_indented:
            _flush_para()
            in_indented_code = True
            prev_was_blank = False
            out_chunks.append(line)
            continue

        in_indented_code = False
        prev_was_blank = False

        # Start of multi-line HTML comment on its own line
        stripped = line.lstrip(" ")
        if stripped.startswith("<!--") and "-->" not in stripped[4:]:
            _flush_para()
            in_html_comment = True
            out_chunks.append(line)
            continue

        para_lines.append(line)

    _flush_para()
    return "".join(out_chunks), embedded, skipped_missing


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


class _RejectRedirectsHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every HTTP redirect so bearer credentials are never forwarded."""

    def _refuse(self, req, fp, code, headers, newurl=None):
        if fp is not None:
            try:
                fp.read()
                fp.close()
            except Exception:
                pass
        location = (headers.get("Location") if headers else None) or newurl or "(none)"
        raise EmbedError(
            f"HTTP {code} redirect refused for {req.get_method()} {req.full_url} "
            f"(Location: {location!r}); authenticated API calls do not follow redirects."
        )

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._refuse(req, fp, code, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        self._refuse(req, fp, code, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _format_api_error(status: int, method: str, url: str, err_body: str) -> str:
    """Extract structured FastAPI/DocPlane error codes (including nested PAGE_REVISION_STALE)."""
    try:
        parsed = json.loads(err_body)
    except json.JSONDecodeError:
        return f"HTTP {status} on {method} {url}: {err_body[:300]}"

    detail = parsed.get("detail") if isinstance(parsed, dict) else None
    if isinstance(detail, dict):
        code = detail.get("code") or detail.get("error_code") or ""
        msg = detail.get("message") or ""
        validation = detail.get("validation")
        if isinstance(validation, dict):
            errors = validation.get("errors") or []
            if errors and isinstance(errors[0], dict):
                first = errors[0]
                nested_code = first.get("code") or ""
                nested_msg = first.get("message") or ""
                extra = []
                if first.get("expected") is not None:
                    extra.append(f"expected={first['expected']}")
                if first.get("current") is not None:
                    extra.append(f"current={first['current']}")
                suffix = f" ({', '.join(extra)})" if extra else ""
                combined_code = f"{code}/{nested_code}" if (code and nested_code) else (nested_code or code)
                return f"HTTP {status} {combined_code} on {method} {url}: {nested_msg or msg}{suffix}".strip()
        return f"HTTP {status} {code} on {method} {url}: {msg or detail}".strip()

    if isinstance(parsed, dict):
        code = parsed.get("error_code") or parsed.get("code") or ""
        msg = parsed.get("message") or (detail if isinstance(detail, str) else "") or err_body[:300]
        return f"HTTP {status} {code} on {method} {url}: {msg}".strip()

    return f"HTTP {status} on {method} {url}: {err_body[:300]}"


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

    opener = urllib.request.build_opener(
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(context=ssl_context),
        _RejectRedirectsHandler(),
    )
    req = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except EmbedError:
        raise
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise EmbedError(_format_api_error(exc.code, method, url, err_body)) from exc
    except urllib.error.URLError as exc:
        raise EmbedError(f"request failed for {method} {url}: {exc.reason}") from exc


def _extract_unique_resolved_page(resolved: dict, page_path: str) -> dict:
    """Parse ``GET /api/v1/resolve?path=...`` (``{matches, count, unique}``)."""
    matches = resolved.get("matches")
    if not isinstance(matches, list):
        raise EmbedError(
            f"unexpected /api/v1/resolve response for {page_path!r}: missing 'matches' list"
        )
    if len(matches) == 0:
        raise EmbedError(f"page not found via /api/v1/resolve: {page_path!r}")
    if len(matches) > 1 or resolved.get("unique") is False:
        raise EmbedError(
            f"ambiguous /api/v1/resolve response for {page_path!r}: {len(matches)} matches"
        )
    match = matches[0]
    if not isinstance(match, dict) or not match.get("resource_id"):
        raise EmbedError(
            f"invalid /api/v1/resolve match for {page_path!r}: missing 'resource_id'"
        )
    return match


def publish_markdown_page(
    *,
    base_url: str,
    page_path: str,
    content: str,
    purpose: str,
    apply: bool,
    token: str,
    expected_revision: Optional[str] = None,
    ca_file: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    http_json: Optional[Callable[..., tuple[int, dict]]] = None,
) -> dict:
    """Resolve ``page_path`` on DocPlane and optionally replace it bound to an explicit revision.

    - Dry-run (``apply=False``): resolves the page via ``GET /api/v1/resolve`` and
      reads ``GET /api/v1/pages/{resource_id}?view=edit_context`` to report the
      current ``resource_id``, ``current_revision``, and ``current_version``. If
      ``expected_revision`` is also supplied in dry-run and does not match the
      live revision, fails closed with ``PAGE_REVISION_STALE``.
    - Apply (``apply=True``): REQUIRES a non-empty caller-supplied
      ``expected_revision`` (never substitutes the latest server revision) and
      submits ``POST /api/v1/pages/{resource_id}/replace`` with that exact
      ``expected_revision`` and ``Idempotency-Key``.
    """
    requester = http_json if http_json is not None else _http_json
    root = base_url.rstrip("/")
    ctx = _build_ssl_context(ca_file)

    pinned_rev = expected_revision.strip() if expected_revision is not None else ""
    if apply and not pinned_rev:
        raise UsageError(
            "--apply requires --expected-revision <rev> (from a dry-run preview or your "
            "original page read); refusing to fetch and substitute the latest revision."
        )

    resolve_url = f"{root}/api/v1/resolve?{urllib.parse.urlencode({'path': page_path})}"
    _, resolved = requester("GET", resolve_url, token=token, ssl_context=ctx, timeout=timeout)
    resolved_page = _extract_unique_resolved_page(resolved, page_path)
    resource_id = str(resolved_page["resource_id"])

    if not apply:
        edit_url = (
            f"{root}/api/v1/pages/{urllib.parse.quote(resource_id, safe='')}?view=edit_context"
        )
        _, edit_ctx = requester("GET", edit_url, token=token, ssl_context=ctx, timeout=timeout)
        current_revision = edit_ctx.get("revision")
        if not current_revision:
            raise EmbedError(f"could not determine current revision for {page_path!r} ({resource_id})")
        if pinned_rev and pinned_rev != current_revision:
            raise EmbedError(
                f"PAGE_REVISION_STALE during preview for {page_path!r}: "
                f"expected={pinned_rev}, current={current_revision}"
            )
        return {
            "mode": "dry_run",
            "page_path": page_path,
            "resource_id": resource_id,
            "current_revision": current_revision,
            "current_version": edit_ctx.get("version"),
            "expected_revision": pinned_rev or current_revision,
            "content_bytes": len(content.encode("utf-8")),
        }

    idem_key = idempotency_key or str(uuid.uuid4())
    replace_url = f"{root}/api/v1/pages/{urllib.parse.quote(resource_id, safe='')}/replace"
    _, result = requester(
        "POST",
        replace_url,
        token=token,
        body={
            "expected_revision": pinned_rev,
            "content": content,
            "purpose": purpose,
        },
        idempotency_key=idem_key,
        ssl_context=ctx,
        timeout=timeout,
    )
    return {
        "mode": "apply",
        "page_path": page_path,
        "resource_id": resource_id,
        "expected_revision": pinned_rev,
        "content_bytes": len(content.encode("utf-8")),
        "idempotency_key": idem_key,
        "result": result,
    }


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
        help=(
            "Inline local images and replace an existing DocPlane page "
            "(dry-run by default; --apply requires --expected-revision)."
        ),
    )
    p_pub.add_argument("markdown", type=Path, help="Local Markdown file to inline and publish.")
    p_pub.add_argument("--url", required=True, help="DocPlane base URL (e.g. https://docs.example.internal).")
    p_pub.add_argument("--page", required=True, help="Canonical DocPlane page path (e.g. reference/board.md).")
    p_pub.add_argument("--purpose", required=True, help="Audit purpose recorded with the replacement.")
    p_pub.add_argument(
        "--expected-revision",
        default=None,
        help="Explicit page revision the content was prepared against (REQUIRED with --apply).",
    )
    p_pub.add_argument("--base-dir", type=Path, default=None, help="Base directory for relative image paths.")
    p_pub.add_argument("--ca-file", default=None, help="Optional CA bundle file for HTTPS verification.")
    p_pub.add_argument("--idempotency-key", default=None, help="Optional explicit Idempotency-Key UUID.")
    p_pub.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="HTTP timeout in seconds.")
    p_pub.add_argument("--ignore-missing", action="store_true", help="Leave missing local image links untouched.")
    p_pub.add_argument(
        "--apply",
        action="store_true",
        help="Publish the replacement (requires --expected-revision; default is dry-run).",
    )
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
    if args.apply and not (args.expected_revision and args.expected_revision.strip()):
        raise UsageError(
            "--apply requires --expected-revision <rev> (from a dry-run preview or your "
            "original page read); refusing to fetch and substitute the latest revision."
        )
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
        expected_revision=args.expected_revision,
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
            print(
                f"  dry-run only; re-run with --expected-revision {pub['current_revision']} --apply to publish.",
                file=sys.stderr,
            )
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
