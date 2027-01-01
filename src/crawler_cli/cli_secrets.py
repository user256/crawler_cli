"""Tell the secret registry which values this CLI run holds.

Values on the command line and in the environment are registered before the
command runs. Values read from files are registered where the file is parsed,
so that a pipe such as ``--headers-file <(pass show site)`` is read only once.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import re
from collections.abc import Mapping
from urllib.parse import parse_qsl, unquote, urlsplit

from .cookies import parse_cookie_pairs
from .redaction import SECRETS

# Headers whose values are ordinary text. Registering one would blank that text
# (a language tag, a host name, a User-Agent) everywhere in the output.
_ORDINARY_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "connection",
        "content-type",
        "dnt",
        "host",
        "origin",
        "pragma",
        "referer",
        "upgrade-insecure-requests",
        "user-agent",
        "x-forwarded-host",
        "x-forwarded-proto",
    }
)
# Cookie values that are settings rather than secrets.
_ORDINARY_VALUES = frozenset({"accepted", "declined", "rejected", "dismissed", "disabled", "necessary"})
_STORE_ARGS = ("baseline_store", "candidate_store", "source_store", "target_store")


def register_cookie(value: str) -> None:
    if value.lower() not in _ORDINARY_VALUES:
        SECRETS.register(value, label="cookie")


def register_header(name: str, value: str) -> None:
    """Register a configured request header value and the credentials inside it."""
    lowered = name.strip().lower()
    value = value.strip()
    if lowered in _ORDINARY_HEADERS or lowered.startswith("sec-"):
        return
    if lowered == "cookie":
        SECRETS.register(value, label="cookie")
        for item in parse_cookie_pairs([value]).values():
            register_cookie(item)
        return
    SECRETS.register(value, label="request-header")
    scheme, _, credential = value.partition(" ")
    credential = credential.strip()
    if lowered in {"authorization", "proxy-authorization"} and credential:
        SECRETS.register(credential, label="request-header")
        if scheme.lower() == "basic":
            try:
                pair = base64.b64decode(credential, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                return
            SECRETS.register(pair.partition(":")[2], label="basic-auth")


def register_url_secrets(url: str, *, label: str) -> None:
    """Register the password in a DSN, proxy or other URL."""
    candidate = url.strip()
    if "://" not in candidate:
        candidate = f"//{candidate}"
    passwords: list[str] = []
    # An unencoded ``/``, ``#`` or ``?`` cuts the password short, and the driver
    # then quotes the first piece back ("invalid literal for int(): ...").
    unencoded = re.match(r"^[^/]*//[^/:@]*:(.*)@", candidate)
    if unencoded:
        passwords += [unencoded.group(1), *re.split(r"[/#?]", unencoded.group(1))]
    try:
        parts = urlsplit(candidate)
        if "@" in parts.netloc:
            passwords.append(parts.netloc.rsplit("@", 1)[0].partition(":")[2])
        passwords += [
            value
            for key, value in parse_qsl(parts.query)
            if key.lower() in {"password", "sslpassword", "token", "apikey", "api_key"}
        ]
    except ValueError:
        pass
    for password in passwords:
        SECRETS.register(password, label=label)
        SECRETS.register(unquote(password), label=label)


def register_proxy(proxy: str) -> None:
    register_url_secrets(proxy, label="proxy-password")
    userinfo = proxy.split("://")[-1].rpartition("@")[0]
    user, _, password = userinfo.partition(":")
    if password:
        SECRETS.register_basic_credentials(unquote(user), unquote(password), label="proxy-password")


def register_run_secrets(args: argparse.Namespace, environ: Mapping[str, str]) -> None:
    """Register every secret visible in the arguments and the environment."""

    def arg(name: str) -> str:
        value = getattr(args, name, None)
        return value if isinstance(value, str) else ""

    for name in ("auth_token", "auth_password", "postgres_password", "api_key"):
        SECRETS.register(arg(name), label=name.replace("_", "-"))
    for name in ("auth_token_env", "auth_password_env"):
        SECRETS.register(environ.get(arg(name)), label=name.replace("_", "-"))
    username = arg("auth_username")
    password = arg("auth_password") or environ.get(arg("auth_password_env"), "")
    if username and password:
        SECRETS.register_basic_credentials(username, password)

    for name in ("postgres_dsn", "maintenance_dsn", *_STORE_ARGS):
        register_url_secrets(arg(name), label="postgres-password")
    for name in _STORE_ARGS:
        register_url_secrets(environ.get(arg(f"{name}_env"), ""), label="postgres-password")
    for name in ("proxy", "obscura_proxy"):
        register_proxy(arg(name))
    proxy_auth = arg("proxy_auth")
    if proxy_auth:
        user, _, proxy_password = proxy_auth.partition(":")
        SECRETS.register_basic_credentials(user, proxy_password, label="proxy-password")
        SECRETS.register(proxy_auth, label="proxy-password")
    register_url_secrets(arg("playwright_cdp_endpoint"), label="cdp-endpoint")

    for line in getattr(args, "request_header", None) or []:
        name, separator, value = line.partition(":")
        # A malformed line is echoed in the error, so register all of it.
        register_header(name, value) if separator else SECRETS.register(line, label="request-header")
    for value in parse_cookie_pairs(getattr(args, "cookies", None) or []).values():
        register_cookie(value)
    seeds = [getattr(args, "seed_urls", None) or []]
    for name in ("url", "urls"):
        value = getattr(args, name, None)
        seeds.append(value if isinstance(value, list) else [value])
    for seed in (seed for group in seeds for seed in group):
        if isinstance(seed, str):
            register_url_secrets(seed, label="url-password")

    for key, value in environ.items():
        upper = key.upper()
        if upper.endswith("POSTGRES_DSN"):
            register_url_secrets(value, label="postgres-password")
        elif upper.endswith("POSTGRES_PASSWORD") or upper in {"PGPASSWORD", "OPENAI_API_KEY"}:
            SECRETS.register(value, label=key)
        elif upper in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}:
            register_proxy(value)
