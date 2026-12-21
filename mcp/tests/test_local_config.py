"""Local (stdio) configuration: token file, API URL and TLS checks."""
from __future__ import annotations

import os
import ssl
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import common  # noqa: E402


def _token_file(tmp_path, mode=0o600, text="dp_ExampleToken123\n"):
    path = tmp_path / "token"
    path.write_text(text)
    os.chmod(path, mode)
    return path


def test_token_file_is_read_and_stripped(tmp_path):
    assert common.read_token_file(str(_token_file(tmp_path))) == "dp_ExampleToken123"
    assert common.read_token_file(str(_token_file(tmp_path, 0o400))) == "dp_ExampleToken123"


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644, 0o620])
def test_token_file_readable_by_others_is_refused(tmp_path, mode):
    with pytest.raises(common.ConfigError, match="group or others"):
        common.read_token_file(str(_token_file(tmp_path, mode)))


def test_symlinked_token_file_is_refused(tmp_path):
    target = _token_file(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(common.ConfigError):
        common.read_token_file(str(link))


def test_token_file_must_hold_one_token(tmp_path):
    for text in ("", "\n", "a b\n", "one\ntwo\n"):
        with pytest.raises(common.ConfigError, match="exactly one token"):
            common.read_token_file(str(_token_file(tmp_path, text=text)))


def test_errors_never_contain_the_token(tmp_path):
    path = _token_file(tmp_path, 0o644, "dp_SecretValue999\n")
    with pytest.raises(common.ConfigError) as caught:
        common.read_token_file(str(path))
    assert "dp_SecretValue999" not in str(caught.value)


def test_token_sources_are_exclusive(tmp_path):
    path = str(_token_file(tmp_path))
    assert common.resolve_token({"DOCPLANE_TOKEN_FILE": path}) == "dp_ExampleToken123"
    assert common.resolve_token({"DOCPLANE_TOKEN": "dp_inline"}) == "dp_inline"
    assert common.resolve_token({}) == ""
    with pytest.raises(common.ConfigError, match="not both"):
        common.resolve_token({"DOCPLANE_TOKEN": "dp_inline", "DOCPLANE_TOKEN_FILE": path})


@pytest.mark.parametrize("url", ["ftp://docs.example.internal", "https://user:pw@docs.example.internal",
                                 "https://docs.example.internal/?token=x", "docs.example.internal"])
def test_unsafe_api_urls_are_refused(url):
    with pytest.raises(common.ConfigError):
        common.check_api_url(url)


def test_remote_api_must_be_https_for_a_local_server():
    common.require_https_for_remote("https://docs.example.internal")
    common.require_https_for_remote("http://127.0.0.1:8010")
    common.require_https_for_remote("http://localhost:8010")
    with pytest.raises(common.ConfigError, match="https"):
        common.require_https_for_remote("http://docs.example.internal")


def test_ca_file(tmp_path):
    assert common.tls_verify({}) is True
    with pytest.raises(common.ConfigError):
        common.tls_verify({"DOCPLANE_CA_FILE": str(tmp_path / "missing.pem")})
    pem = Path(ssl.get_default_verify_paths().cafile or "")
    if pem.is_file():
        assert isinstance(common.tls_verify({"DOCPLANE_CA_FILE": str(pem)}), ssl.SSLContext)


# --- non-regular token paths -------------------------------------------------------------------
# A read-only open() of a FIFO with no writer blocks in the kernel until a writer appears, so the
# FIFO case runs in a child process under a hard timeout: if the bug ever returns, this test fails
# in seconds instead of hanging CI.

_CHILD = (
    "import sys; sys.path.insert(0, sys.argv[1]); import common\n"
    "try:\n"
    "    common.read_token_file(sys.argv[2])\n"
    "except common.ConfigError as exc:\n"
    "    print('REFUSED', exc); sys.exit(0)\n"
    "print('ACCEPTED'); sys.exit(3)\n"
)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_fifo_without_a_writer_is_refused_promptly(tmp_path):
    import subprocess

    fifo = tmp_path / "token.fifo"
    os.mkfifo(fifo, 0o600)
    try:
        done = subprocess.run(
            [sys.executable, "-c", _CHILD, str(Path(common.__file__).resolve().parent), str(fifo)],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:  # pragma: no cover - only on regression
        pytest.fail("read_token_file blocked on a FIFO with no writer")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.startswith("REFUSED") and "regular file" in done.stdout


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_fifo_with_a_writer_is_refused_and_its_data_not_read(tmp_path):
    fifo = tmp_path / "token.fifo"
    os.mkfifo(fifo, 0o600)
    writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)  # keeps a writer attached without blocking
    try:
        os.write(writer, b"dp_ShouldNeverBeRead\n")
        with pytest.raises(common.ConfigError, match="regular file"):
            common.read_token_file(str(fifo))
        assert os.read(writer, 64) == b"dp_ShouldNeverBeRead\n"  # still unread
    finally:
        os.close(writer)


def test_directory_is_refused(tmp_path):
    with pytest.raises(common.ConfigError, match="regular file"):
        common.read_token_file(str(tmp_path))


def test_character_device_is_refused():
    with pytest.raises(common.ConfigError, match="regular file"):
        common.read_token_file("/dev/null")


def test_missing_token_file_is_refused_without_echoing_a_token(tmp_path):
    with pytest.raises(common.ConfigError, match="cannot be opened"):
        common.read_token_file(str(tmp_path / "absent"))
