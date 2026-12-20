"""Unit tests for scripts/embed_image.py (stdlib-only; runs in python:3.11-bookworm CI)."""
from __future__ import annotations

import base64
import json
import struct
import subprocess
import sys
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


def test_inline_markdown_skips_fences_and_external_urls_and_preserves_titles(tmp_path: Path):
    img1 = tmp_path / "board.webp"
    img1.write_bytes(_make_webp_vp8x(500, 300))
    sub = tmp_path / "sub"
    sub.mkdir()
    img2 = sub / "my photo.webp"
    img2.write_bytes(_make_webp_vp8x(400, 200))

    md = (
        "# Hardware\n\n"
        '![Board A](board.webp "Front view")\n'
        "![Board B](<sub/my photo.webp>)\n"
        "![Remote](https://example.com/diagram.png)\n"
        "![Already Inline](data:image/webp;base64,AAAA)\n"
        "```markdown\n"
        "![Inside Backtick Fence](board.webp)\n"
        "```\n"
        "~~~\n"
        "![Inside Tilde Fence](missing-inside-fence.png)\n"
        "~~~\n"
        "![Board Again](board.webp)\n"
    )

    rewritten, embedded, skipped = embed_image.inline_markdown_images(
        md, base_dir=tmp_path, max_width=0, encoder="passthrough"
    )
    assert len(embedded) == 3
    assert skipped == []
    assert '![Board A](data:image/webp;base64,' in rewritten
    assert ' "Front view")' in rewritten
    assert "![Board B](data:image/webp;base64," in rewritten
    assert "![Board Again](data:image/webp;base64," in rewritten
    assert "![Remote](https://example.com/diagram.png)" in rewritten
    assert "![Already Inline](data:image/webp;base64,AAAA)" in rewritten
    assert "![Inside Backtick Fence](board.webp)" in rewritten
    assert "![Inside Tilde Fence](missing-inside-fence.png)" in rewritten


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


def test_publish_uses_secret_file_contract_and_dry_run_default(tmp_path: Path, monkeypatch, capsys):
    sentinel = "dp_live_SENTINEL_NEVER_LOG_ME_987654321"
    tok_file = tmp_path / "token"
    tok_file.write_text(sentinel + "\n", encoding="utf-8")

    img = tmp_path / "pic.webp"
    img.write_bytes(_make_webp_vp8x(320, 240))
    md_file = tmp_path / "page.md"
    md_file.write_text("# Demo\n\n![Pic](pic.webp)\n", encoding="utf-8")

    monkeypatch.setenv("DOCPLANE_TOKEN_FILE", str(tok_file))
    monkeypatch.delenv("DOCPLANE_TOKEN", raising=False)

    calls: list[tuple[str, str, dict | None, str | None]] = []

    def fake_http(method, url, *, token, body=None, idempotency_key=None, **_kwargs):
        assert token == sentinel
        calls.append((method, url, body, idempotency_key))
        if "/api/v1/resolve" in url:
            return 200, {"resource_id": "11111111-2222-3333-4444-555555555555"}
        if "view=edit_context" in url:
            return 200, {"revision": "rev-abc-123"}
        if url.endswith("/replace"):
            return 200, {"certification_state": "CURRENT", "new_revision": "rev-def-456"}
        raise AssertionError(f"unexpected URL {url}")

    with mock.patch.object(embed_image, "_http_json", side_effect=fake_http):
        rc = embed_image.main([
            "publish", str(md_file),
            "--url", "https://docs.example.internal",
            "--page", "reference/demo.md",
            "--purpose", "Embed annotated board photo",
            "--max-width", "0",
            "--encoder", "passthrough",
            "--json",
        ])
        assert rc == 0
        out = capsys.readouterr()
        assert sentinel not in out.out
        assert sentinel not in out.err
        dry_receipt = json.loads(out.out)
        assert dry_receipt["mode"] == "dry_run"
        assert dry_receipt["expected_revision"] == "rev-abc-123"
        assert [c[0] for c in calls] == ["GET", "GET"]

        calls.clear()
        rc = embed_image.main([
            "publish", str(md_file),
            "--url", "https://docs.example.internal",
            "--page", "reference/demo.md",
            "--purpose", "Embed annotated board photo",
            "--idempotency-key", "00000000-0000-4000-8000-000000000001",
            "--max-width", "0",
            "--encoder", "passthrough",
            "--apply",
            "--json",
        ])
        assert rc == 0
        out = capsys.readouterr()
        assert sentinel not in out.out
        assert sentinel not in out.err
        apply_receipt = json.loads(out.out)
        assert apply_receipt["mode"] == "apply"
        assert apply_receipt["result"]["certification_state"] == "CURRENT"
        assert [c[0] for c in calls] == ["GET", "GET", "POST"]
        post_body = calls[2][2]
        assert post_body["expected_revision"] == "rev-abc-123"
        assert "data:image/webp;base64," in post_body["content"]
        assert calls[2][3] == "00000000-0000-4000-8000-000000000001"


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
