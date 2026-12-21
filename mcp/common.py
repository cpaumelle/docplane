"""Shared DocPlane MCP configuration.

The contributor token comes from exactly one of:

* ``DOCPLANE_TOKEN`` (environment), as in the container deployment; or
* ``DOCPLANE_TOKEN_FILE``, for a server run locally as one OS user over stdio.
  The file must be a regular file (not a symlink) owned by the running user and
  not readable or writable by group or others (0600 or 0400).

Setting both is refused. The token is only ever sent in the ``Authorization``
header, never in a URL; a remote ``DOCPLANE_API_URL`` must therefore be https.
``DOCPLANE_CA_FILE`` names a PEM bundle to verify the API's certificate against
(for an internal CA).
"""
from __future__ import annotations

import os
import ssl
import stat
from urllib.parse import urlsplit


class ConfigError(RuntimeError):
    """The MCP server's DocPlane configuration is unsafe or inconsistent."""


def read_token_file(path: str) -> str:
    # O_NONBLOCK: opening a FIFO that has no writer must fail fast rather than block before the
    # S_ISREG check below can refuse it. It does not change how a regular file is read.
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ConfigError(f"DOCPLANE_TOKEN_FILE cannot be opened ({exc.strerror}); it must be a regular file, not a symlink") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError("DOCPLANE_TOKEN_FILE must be a regular file")
        if info.st_uid != os.geteuid():
            raise ConfigError("DOCPLANE_TOKEN_FILE must be owned by the user running the MCP server")
        if info.st_mode & 0o077:
            raise ConfigError("DOCPLANE_TOKEN_FILE must not be accessible to group or others (chmod 600)")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            token = handle.read().strip()
    finally:
        if fd >= 0:
            os.close(fd)
    if not token or any(ch.isspace() for ch in token):
        raise ConfigError("DOCPLANE_TOKEN_FILE must hold exactly one token")
    return token


def resolve_token(environ=os.environ) -> str:
    inline = environ.get("DOCPLANE_TOKEN", "")
    path = environ.get("DOCPLANE_TOKEN_FILE", "")
    if inline and path:
        raise ConfigError("set DOCPLANE_TOKEN or DOCPLANE_TOKEN_FILE, not both")
    return read_token_file(path) if path else inline


def check_api_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ConfigError("DOCPLANE_API_URL must be an http(s) URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ConfigError("DOCPLANE_API_URL must not carry credentials, a query or a fragment")
    return url.rstrip("/")


def require_https_for_remote(url: str) -> None:
    """For a locally run server: the bearer token never leaves the host in clear text."""
    host = urlsplit(url).hostname or ""
    if urlsplit(url).scheme != "https" and host not in {"localhost", "127.0.0.1", "::1"}:
        raise ConfigError("DOCPLANE_API_URL must be https when the API is not on this host")


def tls_verify(environ=os.environ):
    ca_file = environ.get("DOCPLANE_CA_FILE", "")
    if not ca_file:
        return True
    if not os.path.isfile(ca_file):
        raise ConfigError("DOCPLANE_CA_FILE does not name a readable file")
    return ssl.create_default_context(cafile=ca_file)


DOCPLANE_API_URL = check_api_url(os.environ.get("DOCPLANE_API_URL", "http://docs-api:8010"))
DOCPLANE_TOKEN = resolve_token()
HTTP_VERIFY = tls_verify()
MCP_SERVER_NAME = os.environ.get("MCP_SERVER_NAME", "docplane")
# Optional allowlisted directory for write_doc's content_path variant
# (docplane#88): large documents are read by the MCP server itself instead of
# transiting the calling agent's context. Empty = the variant is disabled.
DOCPLANE_MCP_CONTENT_DIR = os.environ.get("DOCPLANE_MCP_CONTENT_DIR", "")
