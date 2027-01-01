"""What each command-line argument that takes text can hold.

Every such argument of every subcommand is listed in exactly one group, and a
test fails when the parser gains one that is not. Arguments limited to fixed
choices or numbers need no entry.
"""

from __future__ import annotations

from collections.abc import Callable


def _whole(item: str) -> list[str]:
    return [item]


def _comma_list(item: str) -> list[str]:
    return item.split(",")


def _before_file(item: str) -> list[str]:
    """``HOST=FILE``: every part before the last ``=``, so that no piece of a password passes."""
    return item.split("=")[:-1] or [item]


def _domain(item: str) -> list[str]:
    """``DOMAIN=UA``: a User-Agent may hold an e-mail address after its first space."""
    return _before_file(item.split(maxsplit=1)[0]) if item.strip() else []


def _both_sides(item: str) -> list[str]:
    return item.split("=")


# Hosts and URLs of the site being examined: userinfo is refused. Each entry is
# the name shown in the refusal and how to find the URLs in one value.
SITE_ARGUMENTS: dict[str, tuple[str, Callable[[str], list[str]]]] = {
    "url": ("the URL argument", _whole),
    "seed_urls": ("--seed-url", _whole),
    "urls": ("--urls", _whole),
    "base_url": ("--base-url", _whole),
    "site_host": ("--site-host", _whole),
    "allowed_hosts": ("--allowed-hosts", _comma_list),
    "label": ("--label", _whole),
    "robots_txt": ("--robots-txt", _before_file),
    "ua": ("--ua", _domain),
    "replace": ("--replace", _both_sides),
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
