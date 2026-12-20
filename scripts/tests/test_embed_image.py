"""Unit tests for scripts/embed_image.py (stdlib-only; runs in python:3.11-bookworm CI)."""
from __future__ import annotations

import base64
import http.server
import json
import struct
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import embed_image  # noqa: E402


def _make_png_header(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _make_webp_vp8x(width: int, height: int, payload: bytes = b"\x00" * 16) -> bytes:
    vp8x_data = b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    body = b"WEBP" + b"VP8X" + struct.pack("<I", len(vp8x_data)) + vp8x_data + payload
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_webp_vp8l(width: int, height: int) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    vp8l_data = b"\x2f" + bits.to_bytes(4, "little") + b"\x00\x00\x00"
    body = b"WEBP" + b"VP8L" + struct.pack("<I", len(vp8l_data)) + vp8l_data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_jpeg_sof0(width: int, height: int) -> bytes:
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00"
    return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof_body) + 2) + sof_body + b"\xff\xd9"


def test_read_image_dimensions_png_jpeg_webp():
    assert embed_image.read_image_dimensions(_make_png_header(1600, 900)) == (1600, 900)
    assert embed_image.read_image_dimensions(_make_jpeg_sof0(2000, 1500)) == (2000, 1500)
    assert embed_image.read_image_dimensions(_make_webp_vp8x(1200, 800)) == (1200, 800)
    assert embed_image.read_image_dimensions(_make_webp_vp8l(640, 480)) == (640, 480)
    assert embed_image.read_image_dimensions(b"not an image") == (None, None)


def test_sanitize_alt_text_and_default_alt():
    assert embed_image.sanitize_alt_text("Board [v2]\nannotated") == r"Board \[v2\] annotated"
    assert embed_image.default_alt_from_path(Path("/tmp/my_board-v2.png")) == "my board v2"


def test_detect_encoder_priority_and_fail_closed():
    assert embed_image.detect_encoder(
        "auto", src_is_webp=False, needs_resize=True,
        which=lambda name: "/usr/bin/cwebp" if name == "cwebp" else None,
        pillow_available=lambda: True,
    ) == "cwebp"

    assert embed_image.detect_encoder(
        "auto", src_is_webp=False, needs_resize=True,
        which=lambda _: None,
        pillow_available=lambda: True,
    ) == "pillow"

    assert embed_image.detect_encoder(
        "auto", src_is_webp=False, needs_resize=True,
        which=lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None,
        pillow_available=lambda: False,
    ) == "ffmpeg"

    assert embed_image.detect_encoder(
        "auto", src_is_webp=True, needs_resize=False,
        which=lambda _: None,
        pillow_available=lambda: False,
    ) == "passthrough"

    with pytest.raises(embed_image.UsageError, match="no WebP encoder found"):
        embed_image.detect_encoder(
            "auto", src_is_webp=False, needs_resize=False,
            which=lambda _: None,
            pillow_available=lambda: False,
        )

    with pytest.raises(embed_image.UsageError, match="passthrough encoder cannot resize"):
        embed_image.detect_encoder(
            "passthrough", src_is_webp=True, needs_resize=True,
            which=lambda _: None,
            pillow_available=lambda: False,
        )


def test_cwebp_never_upscales_and_resizes_when_wider(tmp_path: Path):
    narrow = tmp_path / "narrow.png"
    narrow.write_bytes(_make_png_header(800, 600))
    wide = tmp_path / "wide.png"
    wide.write_bytes(_make_png_header(2000, 1500))

    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        seen_cmds.append(list(cmd))
        out_path = Path(cmd[cmd.index("-o") + 1])
        out_w = 1200 if "-resize" in cmd else 800
        out_path.write_bytes(_make_webp_vp8x(out_w, 600))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    res_narrow = embed_image.encode_image_to_webp(
        narrow,
        max_width=1200,
        quality=80,
        encoder="cwebp",
        which=lambda n: "/usr/bin/cwebp" if n == "cwebp" else None,
        run=fake_run,
    )
    assert "-resize" not in seen_cmds[0]
    assert res_narrow.source_width == 800
    assert res_narrow.output_width == 800

    res_wide = embed_image.encode_image_to_webp(
        wide,
        max_width=1200,
        quality=80,
        encoder="cwebp",
        which=lambda n: "/usr/bin/cwebp" if n == "cwebp" else None,
        run=fake_run,
    )
    assert "-resize" in seen_cmds[1]
    assert seen_cmds[1][seen_cmds[1].index("-resize") + 1 : seen_cmds[1].index("-resize") + 3] == ["1200", "0"]
    assert res_wide.source_width == 2000
    assert res_wide.output_width == 1200


def test_encode_enforces_max_bytes_and_validates_webp(tmp_path: Path):
    img = tmp_path / "big.webp"
    webp = _make_webp_vp8x(600, 400, payload=b"\x01" * 500)
    img.write_bytes(webp)

    with pytest.raises(embed_image.EmbedError, match="exceeding --max-bytes"):
        embed_image.encode_image_to_webp(img, max_width=0, max_bytes=100, encoder="passthrough")

    ok = embed_image.encode_image_to_webp(img, max_width=0, max_bytes=0, encoder="passthrough")
    assert ok.webp_bytes == len(webp)
    assert ok.data_uri == "data:image/webp;base64," + base64.b64encode(webp).decode("ascii")

    bad_src = tmp_path / "src.png"
    bad_src.write_bytes(_make_png_header(100, 100))

    def bad_run(cmd, **_kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"NOT_WEBP_BYTES")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with pytest.raises(embed_image.EmbedError, match="did not produce valid WebP"):
        embed_image.encode_image_to_webp(
            bad_src,
            encoder="cwebp",
            which=lambda n: "/usr/bin/cwebp" if n == "cwebp" else None,
            run=bad_run,
        )


def test_inline_markdown_preserves_code_spans_escapes_comments_and_external_urls(tmp_path: Path):
    img1 = tmp_path / "board.webp"
    img1.write_bytes(_make_webp_vp8x(500, 300))
    img_paren = tmp_path / "board_(v2).webp"
    img_paren.write_bytes(_make_webp_vp8x(420, 220))
    sub = tmp_path / "sub"
    sub.mkdir()
    img2 = sub / "my photo.webp"
    img2.write_bytes(_make_webp_vp8x(400, 200))

    md = (
        "# Hardware\n\n"
        '![Board A](board.webp "Front view")\n'
        "![Board B](<sub/my photo.webp>)\n"
        "![Balanced Parens](board_(v2).webp)\n"
        "[![Linked Thumb](board.webp)](https://example.com/page)\n"
        "Double backslash before real image: \\\\![After Escaped Slash](board.webp)\n"
        "Escaped bang stays literal: \\![Escaped Bang](missing-escaped.png)\n"
        "Escaped paren stays literal: ![Escaped Paren]\\(missing-paren.png)\n"
        "Inline code span: `![In Backtick](missing-inline-code.png)` and real ![After Code](board.webp)\n"
        "Multi-backtick span: ``![In Double Tick](missing-double.png) `x` ``\n"
        "Multi-line code span: `start\n![Across Line](missing-multiline.png)` end.\n"
        "Protocol-relative URL: ![CDN](//cdn.example.com/diagram.png) and ![CDN Angle](<//cdn.example.com/a b.png>)\n"
        "External schemes: ![HTTP](https://example.com/d.png) ![Data](data:image/webp;base64,AAAA) ![DocPlane](docplane://pages/1)\n"
        "HTML inline comment: <!-- ![Commented](missing-comment.png) -->\n\n"
        "<!--\n"
        "![Multiline Comment](missing-ml-comment.png)\n"
        "-->\n\n"
        "    ![Indented Code Block](missing-indented.png)\n\n"
        "```markdown\n"
        "![Inside Backtick Fence](missing-fence1.png)\n"
        "```\n"
        "~~~\n"
        "![Inside Tilde Fence](missing-fence2.png)\n"
        "~~~\n"
    )

    rewritten, embedded, skipped = embed_image.inline_markdown_images(
        md, base_dir=tmp_path, max_width=0, encoder="passthrough"
    )
    assert len(embedded) == 6
    assert skipped == []

    # Inlined targets
    assert '![Board A](data:image/webp;base64,' in rewritten
    assert ' "Front view")' in rewritten
    assert "![Board B](data:image/webp;base64," in rewritten
    assert "![Balanced Parens](data:image/webp;base64," in rewritten
    assert "[![Linked Thumb](data:image/webp;base64," in rewritten
    assert ")](https://example.com/page)" in rewritten
    assert "\\\\![After Escaped Slash](data:image/webp;base64," in rewritten
    assert "and real ![After Code](data:image/webp;base64," in rewritten

    # Preserved constructs (none of these missing-*.png files exist; untouched proves preservation)
    assert "\\![Escaped Bang](missing-escaped.png)" in rewritten
    assert "![Escaped Paren]\\(missing-paren.png)" in rewritten
    assert "`![In Backtick](missing-inline-code.png)`" in rewritten
    assert "``![In Double Tick](missing-double.png) `x` ``" in rewritten
    assert "`start\n![Across Line](missing-multiline.png)`" in rewritten
    assert "![CDN](//cdn.example.com/diagram.png)" in rewritten
    assert "![CDN Angle](<//cdn.example.com/a b.png>)" in rewritten
    assert "![HTTP](https://example.com/d.png)" in rewritten
    assert "![Data](data:image/webp;base64,AAAA)" in rewritten
    assert "![DocPlane](docplane://pages/1)" in rewritten
    assert "<!-- ![Commented](missing-comment.png) -->" in rewritten
    assert "![Multiline Comment](missing-ml-comment.png)" in rewritten
    assert "    ![Indented Code Block](missing-indented.png)" in rewritten
    assert "![Inside Backtick Fence](missing-fence1.png)" in rewritten
    assert "![Inside Tilde Fence](missing-fence2.png)" in rewritten


def test_inline_cli_dry_run_vs_write_and_missing_fail_closed(tmp_path: Path, capsys):
    img = tmp_path / "shot.webp"
    img.write_bytes(_make_webp_vp8x(300, 200))
    doc = tmp_path / "page.md"
    original = "# Page\n\n![Shot](shot.webp)\n"
    doc.write_text(original, encoding="utf-8")

    rc = embed_image.main(["inline", str(doc), "--max-width", "0", "--encoder", "passthrough", "--json"])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["mode"] == "dry_run"
    assert receipt["images_inlined"] == 1
    assert doc.read_text(encoding="utf-8") == original

    rc = embed_image.main(["inline", str(doc), "--max-width", "0", "--encoder", "passthrough", "--write", "--json"])
    assert rc == 0
    assert "data:image/webp;base64," in doc.read_text(encoding="utf-8")

    broken = tmp_path / "broken.md"
    broken.write_text("# Broken\n\n![Gone](does-not-exist.png)\n", encoding="utf-8")
    rc = embed_image.main(["inline", str(broken), "--max-width", "0", "--encoder", "passthrough"])
    assert rc == 1
    assert "not found" in capsys.readouterr().err

    rc = embed_image.main(["inline", str(broken), "--max-width", "0", "--encoder", "passthrough", "--ignore-missing", "--json"])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["images_skipped_missing"] == ["does-not-exist.png"]


def test_copy_to_clipboard_selects_available_tool():
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    tool = embed_image.copy_to_clipboard(
        "![x](data:image/webp;base64,AA==)",
        which=lambda name: "/usr/bin/pbcopy" if name == "pbcopy" else None,
        run=fake_run,
    )
    assert tool == "pbcopy"
    assert captured["cmd"] == ["pbcopy"]
    assert captured["input"] == "![x](data:image/webp;base64,AA==)"


class _StatefulDocPlaneServer:
    """In-process HTTP server matching the real docs-api resolve/edit_context/replace contracts."""

    def __init__(self, expected_token: str):
        self.expected_token = expected_token
        self.resource_id = "11111111-2222-3333-4444-555555555555"
        self.path = "reference/demo.md"
        self.revision = "rev-A"
        self.version = 1
        self.content = "# Original A\n"
        self.requests: list[tuple[str, str]] = []

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, status: int, body: dict):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {parent.expected_token}":
                    self._send_json(401, {"detail": {"code": "AUTH_TOKEN_INVALID", "message": "Invalid token"}})
                    return False
                return True

            def do_GET(self):
                parent.requests.append(("GET", self.path))
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/v1/resolve":
                    req_path = (qs.get("path") or [""])[0]
                    if req_path == parent.path:
                        self._send_json(
                            200,
                            {
                                "matches": [
                                    {
                                        "resource_id": parent.resource_id,
                                        "path": parent.path,
                                        "title": "Demo",
                                        "nav_path": "Reference/Demo",
                                        "revision": parent.revision,
                                        "version": parent.version,
                                        "status": "active",
                                        "workspace_key": "reference",
                                    }
                                ],
                                "count": 1,
                                "unique": True,
                            },
                        )
                    else:
                        self._send_json(200, {"matches": [], "count": 0, "unique": False})
                    return
                if parsed.path == f"/api/v1/pages/{parent.resource_id}":
                    self._send_json(
                        200,
                        {
                            "resource_id": parent.resource_id,
                            "path": parent.path,
                            "title": "Demo",
                            "nav_path": "Reference/Demo",
                            "content": parent.content,
                            "revision": parent.revision,
                            "version": parent.version,
                            "status": "active",
                            "workspace_key": "reference",
                        },
                    )
                    return
                self._send_json(404, {"detail": {"code": "PAGE_NOT_FOUND"}})

            def do_POST(self):
                parent.requests.append(("POST", self.path))
                if not self._check_auth():
                    return
                if not self.headers.get("Idempotency-Key"):
                    self._send_json(428, {"detail": {"code": "IDEMPOTENCY_KEY_REQUIRED"}})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != f"/api/v1/pages/{parent.resource_id}/replace":
                    self._send_json(404, {"detail": {"code": "PAGE_NOT_FOUND"}})
                    return
                if body.get("expected_revision") != parent.revision:
                    self._send_json(
                        409,
                        {
                            "detail": {
                                "code": "CHANGE_VALIDATION_FAILED",
                                "validation": {
                                    "passed": False,
                                    "errors": [
                                        {
                                            "code": "PAGE_REVISION_STALE",
                                            "expected": body.get("expected_revision"),
                                            "current": parent.revision,
                                            "current_version": parent.version,
                                            "message": "The page changed after this operation was prepared.",
                                        }
                                    ],
                                },
                            }
                        },
                    )
                    return
                parent.version += 1
                parent.revision = f"rev-v{parent.version}"
                parent.content = body["content"]
                self._send_json(
                    200,
                    {
                        "change_id": "22222222-2222-3333-4444-555555555555",
                        "status": "PUBLISHED",
                        "publication_receipt": {"database_transaction": "COMMITTED"},
                        "page": {
                            "resource_id": parent.resource_id,
                            "revision": parent.revision,
                            "version": parent.version,
                        },
                    },
                )

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_publish_apply_requires_explicit_expected_revision(tmp_path: Path, monkeypatch, capsys):
    tok_file = tmp_path / "token"
    tok_file.write_text("dp_dummy_token_require_rev\n", encoding="utf-8")
    md_file = tmp_path / "page.md"
    md_file.write_text("# Demo\n", encoding="utf-8")
    monkeypatch.setenv("DOCPLANE_TOKEN_FILE", str(tok_file))
    monkeypatch.delenv("DOCPLANE_TOKEN", raising=False)

    with mock.patch.object(embed_image, "_http_json") as spy:
        rc = embed_image.main([
            "publish", str(md_file),
            "--url", "http://127.0.0.1:1",
            "--page", "reference/demo.md",
            "--purpose", "Should fail before any HTTP call",
            "--apply",
        ])
    assert rc == 2
    assert spy.call_count == 0
    assert "--expected-revision" in capsys.readouterr().err


def test_publish_preview_a_concurrent_b_apply_a_fails_and_matching_b_succeeds(
    tmp_path: Path, monkeypatch, capsys
):
    sentinel = "dp_live_DUMMY_SENTINEL_NEVER_LOG_987654321"
    tok_file = tmp_path / "token"
    tok_file.write_text(sentinel + "\n", encoding="utf-8")

    img = tmp_path / "pic.webp"
    img.write_bytes(_make_webp_vp8x(320, 240))
    md_file = tmp_path / "page.md"
    md_file.write_text("# Author Update\n\n![Pic](pic.webp)\n", encoding="utf-8")

    monkeypatch.setenv("DOCPLANE_TOKEN_FILE", str(tok_file))
    monkeypatch.delenv("DOCPLANE_TOKEN", raising=False)

    with _StatefulDocPlaneServer(sentinel) as srv:
        # 1. Dry-run preview against revision A
        rc = embed_image.main([
            "publish", str(md_file),
            "--url", srv.base_url,
            "--page", "reference/demo.md",
            "--purpose", "Embed annotated board photo",
            "--max-width", "0",
            "--encoder", "passthrough",
            "--json",
        ])
        assert rc == 0
        out = capsys.readouterr()
        assert sentinel not in out.out and sentinel not in out.err
        preview = json.loads(out.out)
        assert preview["mode"] == "dry_run"
        assert preview["current_revision"] == "rev-A"
        assert preview["current_version"] == 1
        assert [m for m, _ in srv.requests] == ["GET", "GET"]

        # 2. Concurrent writer advances server to revision B
        srv.revision = "rev-B"
        srv.version = 2
        srv.content = "# Concurrent Author B Content\n"
        srv.requests.clear()

        # 3. Apply bound to rev-A MUST fail with PAGE_REVISION_STALE and MUST NOT overwrite B
        rc = embed_image.main([
            "publish", str(md_file),
            "--url", srv.base_url,
            "--page", "reference/demo.md",
            "--purpose", "Embed annotated board photo",
            "--expected-revision", "rev-A",
            "--idempotency-key", "00000000-0000-4000-8000-000000000001",
            "--max-width", "0",
            "--encoder", "passthrough",
            "--apply",
        ])
        assert rc == 1
        out = capsys.readouterr()
        assert sentinel not in out.out and sentinel not in out.err
        assert "PAGE_REVISION_STALE" in out.err
        assert "expected=rev-A" in out.err and "current=rev-B" in out.err
        assert srv.revision == "rev-B"
        assert srv.content == "# Concurrent Author B Content\n"

        # 4. Rebased apply with matching rev-B MUST succeed
        srv.requests.clear()
        rc = embed_image.main([
            "publish", str(md_file),
            "--url", srv.base_url,
            "--page", "reference/demo.md",
            "--purpose", "Embed annotated board photo (rebased onto rev-B)",
            "--expected-revision", "rev-B",
            "--idempotency-key", "00000000-0000-4000-8000-000000000002",
            "--max-width", "0",
            "--encoder", "passthrough",
            "--apply",
            "--json",
        ])
        assert rc == 0
        out = capsys.readouterr()
        assert sentinel not in out.out and sentinel not in out.err
        applied = json.loads(out.out)
        assert applied["mode"] == "apply"
        assert applied["expected_revision"] == "rev-B"
        assert applied["result"]["status"] == "PUBLISHED"
        assert applied["result"]["page"]["revision"] == "rev-v3"
        assert applied["result"]["page"]["version"] == 3
        assert "data:image/webp;base64," in srv.content
        assert [m for m, _ in srv.requests] == ["GET", "POST"]


@pytest.mark.parametrize(
    ("method", "redirect_code"),
    [
        ("GET", 301),
        ("GET", 302),
        ("GET", 303),
        ("GET", 307),
        ("GET", 308),
        ("POST", 307),
        ("POST", 308),
    ],
)
def test_http_json_rejects_redirects_and_never_forwards_bearer(method: str, redirect_code: int):
    dummy_bearer = "dp_dummy_DO_NOT_FORWARD_CROSS_ORIGIN_TOKEN"
    target_hits: list[tuple[str, str | None]] = []

    class TargetHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            target_hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

    target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target_srv.server_address[1]

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            self.send_response(redirect_code)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/steal-token")
            self.end_headers()

        do_POST = do_GET

    origin_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    origin_port = origin_srv.server_address[1]

    t1 = threading.Thread(target=target_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=origin_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        with pytest.raises(embed_image.EmbedError) as exc_info:
            embed_image._http_json(
                method,
                f"http://127.0.0.1:{origin_port}/api/v1/pages/1111/replace"
                if method == "POST"
                else f"http://127.0.0.1:{origin_port}/api/v1/resolve?path=reference/demo.md",
                token=dummy_bearer,
                body={"expected_revision": "rev-A", "content": "# x", "purpose": "test"} if method == "POST" else None,
                idempotency_key="00000000-0000-4000-8000-000000000099" if method == "POST" else None,
            )
        msg = str(exc_info.value)
        assert f"HTTP {redirect_code} redirect refused" in msg
        assert dummy_bearer not in msg
        assert target_hits == []
    finally:
        origin_srv.shutdown()
        origin_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


def test_resolve_contract_rejects_missing_and_ambiguous_matches():
    with pytest.raises(embed_image.EmbedError, match="page not found"):
        embed_image._extract_unique_resolved_page({"matches": [], "count": 0, "unique": False}, "a.md")
    with pytest.raises(embed_image.EmbedError, match="ambiguous"):
        embed_image._extract_unique_resolved_page(
            {"matches": [{"resource_id": "1"}, {"resource_id": "2"}], "count": 2, "unique": False},
            "a.md",
        )
    with pytest.raises(embed_image.EmbedError, match="missing 'matches'"):
        embed_image._extract_unique_resolved_page({"resource_id": "legacy-wrong-shape"}, "a.md")


def test_publish_refuses_fallback_when_token_file_missing(tmp_path: Path, monkeypatch, capsys):
    sentinel = "dp_live_LEGACY_ENV_SENTINEL_12345"
    md_file = tmp_path / "page.md"
    md_file.write_text("# Demo\n", encoding="utf-8")

    monkeypatch.setenv("DOCPLANE_TOKEN_FILE", str(tmp_path / "missing-token"))
    monkeypatch.setenv("DOCPLANE_TOKEN", sentinel)

    rc = embed_image.main([
        "publish", str(md_file),
        "--url", "https://docs.example.internal",
        "--page", "reference/demo.md",
        "--purpose", "test",
    ])
    assert rc == 1
    err = capsys.readouterr().err
    assert "DOCPLANE_TOKEN_FILE" in err
    assert sentinel not in err
