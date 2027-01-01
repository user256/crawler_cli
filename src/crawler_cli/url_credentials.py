"""Refuse operator-supplied URLs that carry a user name or password.

A seed URL is stored, reported and published (in sitemaps) as written, so its
credentials are refused before anything happens. URLs discovered on a site are
the site's own published content and are not checked. Proxy URLs and database
DSNs carry credentials by design and never pass through here.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

ADVICE = "use --auth-type basic with --auth-username and --auth-password-env"
_NOT_WEB = ("mailto:", "tel:", "data:")


class CredentialsInURLError(ValueError):
    """An operator-supplied URL holds a user name or password (never quoted)."""

    def __init__(self, source: str) -> None:
        super().__init__(f"{source} contains a user name or password in a URL; {ADVICE}")


def has_userinfo(value: str) -> bool:
    """Whether *value*, a URL or a bare host, carries ``user@`` or ``user:password@``."""
    text = value.strip()
    if "@" not in text or text.lower().startswith(_NOT_WEB) or (text.startswith("/") and not text.startswith("//")):
        return False
    try:
        parts = urlsplit(text if "://" in text or text.startswith("//") else f"//{text}")
    except ValueError:
        return True
    if "@" in parts.netloc:
        return True
    # An unencoded "/", "#" or "?" in a password ends the host early and leaves
    # the start of the password where the port belongs.
    try:
        _ = parts.port
    except ValueError:
        return True
    return False


def refuse_userinfo(values: Iterable[str], source: str) -> None:
    """Raise if any of *values* carries credentials, naming *source* and its position."""
    for number, value in enumerate(values, start=1):
        if has_userinfo(value):
            raise CredentialsInURLError(f"{source} number {number}")


def host_and_port(value: str) -> str:
    """The lower-case ``host[:port]`` of a URL or bare host, never its userinfo."""
    text = value.strip()
    try:
        parts = urlsplit(text if "://" in text or text.startswith("//") else f"//{text}")
    except ValueError:
        return ""
    # A mis-encoded password can leave the user name looking like the host.
    if "@" not in parts.netloc and has_userinfo(text):
        return ""
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{host}:{port}" if host and port else host
