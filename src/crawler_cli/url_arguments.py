"""What each command-line argument that takes text can hold.

Every such argument of every subcommand is listed in exactly one group, and a
test fails when the parser gains one that is not. Arguments limited to fixed
choices or numbers need no entry.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable

from .url_credentials import has_userinfo

# A scheme or a leading ``//``; the bound keeps the match linear.
_URL_PREFIX = re.compile(r"\s*(?:[a-zA-Z][a-zA-Z0-9+.\-]{0,31}:)?//")
# A dotted name, localhost or a bracketed IPv6 address, each with an optional port.
_PLAIN_HOST = re.compile(r"(?:[\w\-]+(?:\.[\w\-]+)+|localhost|\[([0-9a-f:.]+)\])(?::\d{1,5})?", re.IGNORECASE)


def _is_plain_host(text: str) -> bool:
    """Whether *text* is a complete host, with or without a port."""
    match = _PLAIN_HOST.fullmatch(text)
    if match and not match[1]:
        return True
    try:
        ipaddress.IPv6Address(match[1] if match else text)
    except ValueError:
        return False
    return True


def split_pair(item: str) -> tuple[str, str, str]:
    """Split ``NAME=VALUE`` as every command that takes one does: at the first ``=``."""
    return item.partition("=")


def _cut_userinfo(head: str, tail: str) -> bool:
    """Whether the ``=`` that split an item fell inside a URL's userinfo.

    Then *head* is an unfinished authority and *tail* starts with its ``@``.
    """
    authority = _URL_PREFIX.sub("", head, count=1)
    start = re.split(r"[/?#\s]", tail, maxsplit=1)[0]
    return not any(mark in authority for mark in "/?#") and "@" in start


def _whole(item: str) -> bool:
    return has_userinfo(item)


def _comma_list(item: str) -> bool:
    return any(has_userinfo(part) for part in item.split(","))


def _host_value(item: str) -> bool:
    """``HOST=FILE`` or ``DOMAIN=UA``: the host, including one cut at a ``=`` in its password."""
    head, _, tail = split_pair(item)
    # A plain host or file name may hold an "@" after the "="; only a head that
    # has a scheme, "//" or ":" can be the start of "user:password". A complete
    # "host:port" is read as a host, not as a dotted user name and a numeric password.
    if _is_plain_host(head.strip()):
        return False
    return has_userinfo(head) or (":" in head or head.startswith("//")) and _cut_userinfo(head, tail)


def _replacement(item: str) -> bool:
    """``FROM=TO`` is literal text: only a side written as a URL is checked."""
    head, _, tail = split_pair(item)
    if any(_URL_PREFIX.match(side) and has_userinfo(side) for side in (head, tail)):
        return True
    return bool(_URL_PREFIX.match(head)) and _cut_userinfo(head, tail)


# Hosts and URLs of the site being examined: userinfo is refused. Each entry is
# the name shown in the refusal and whether one value carries credentials.
SITE_ARGUMENTS: dict[str, tuple[str, Callable[[str], bool]]] = {
    "url": ("the URL argument", _whole),
    "seed_urls": ("--seed-url", _whole),
    "urls": ("--urls", _whole),
    "base_url": ("--base-url", _whole),
    "site_host": ("--site-host", _whole),
    "allowed_hosts": ("--allowed-hosts", _comma_list),
    "label": ("--label", _whole),
    "robots_txt": ("--robots-txt", _host_value),
    "ua": ("--ua", _host_value),
    "replace": ("--replace", _replacement),
}

# Files whose URLs are requested or stored: their readers refuse userinfo. The
# scope manifest is rejected by its own validation.
CHECKED_FILES = frozenset({"csv_file", "pairs", "site_profile", "probe_utility_paths", "scope_manifest"})

# Exports of a site's or a third party's own URLs, read as data and not requested.
EXPORTED_DATA = frozenset({"file", "sitemap_files", "gsc_exports", "backlinks_exports"})

# The operator's own services. Their URLs carry credentials by design.
SERVICES = frozenset(
    """proxy proxy_auth proxy_file obscura_proxy obscura_host playwright_cdp_endpoint playwright_cdp_host
    postgres_dsn postgres_host postgres_port postgres_user postgres_password postgres_db maintenance_dsn
    baseline_store baseline_store_env candidate_store candidate_store_env source_store source_store_env
    target_store target_store_env api_key google_sheets_credentials google_sheets_folder
    google_sheets_template google_sheets_contract google_sheets_title""".split()
)

# Names, paths, patterns, secrets and local files that hold no URL to request.
NOT_A_URL = frozenset(
    """allow_network_cidrs analytics_expected_id audit auth_password auth_password_env auth_password_file auth_token auth_token_env
    auth_token_file auth_username backlinks_column baseline_json baseline_label baseline_run candidate_json
    candidate_label candidate_path candidate_run confirm cookies cookies_file crawl_run_id csv_column csv_out
    csv_template_column curl_impersonate custom_ua data expected_id exposure_inventory extraction_rules
    gsc_column html_report inventory_interaction_evidence model model_revision obscura_binary obscura_version
    observations out output output_dir path_exclude path_restriction playwright_channel
    playwright_executable_path playwright_profile_directory playwright_user_data_dir portal_url_policy
    primary_lang questions referring_column render_comparison reports request_header request_headers_file
    resume save_to search_evidence source_artifact source_column source_label source_run target_artifact
    target_column target_label target_run ticket_language time_sequenced_section vendor
    wait_for_selector""".split()
)
