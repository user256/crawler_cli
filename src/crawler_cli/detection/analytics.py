"""Analytics, tag manager, marketing pixel and A/B-test platform detection."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal

from ..models import FetchResponse
from ..response_headers import header_lines


@dataclass(slots=True)
class AnalyticsHit:
    """A single detected analytics vendor signal."""

    vendor: str
    category: Literal["tag_manager", "analytics", "pixel", "ab_test"]
    identifier: str | None
    evidence_type: Literal["script_src", "inline_js", "noscript_iframe", "cookie", "header", "meta", "web_pixel_config"]
    evidence_snippet: str
    confidence: float


@dataclass(slots=True)
class AnalyticsDetectionResult:
    """Result of analytics detection — zero or more hits per page."""

    hits: list[AnalyticsHit]


class AnalyticsDetector:
    """Detects mainstream analytics / tag-management platforms from HTML & headers."""

    # Precompiled regex tables — built once per instance.
    # Each entry: (vendor, category, evidence_type, pattern_regex, identifier_regex_or_none, confidence)

    _SCRIPT_PATTERNS: list[tuple[str, str, str, re.Pattern[str], re.Pattern[str] | None, float]] = [
        # Tag managers
        (
            "gtm",
            "tag_manager",
            "script_src",
            re.compile(r"googletagmanager\.com/gtm\.js\?id=(GTM-[A-Z0-9]+)"),
            None,
            1.0,
        ),
        (
            "gtm",
            "tag_manager",
            "script_src",
            re.compile(r"googletagmanager\.com/gtag/js\?id=(GTM-[A-Z0-9]+)"),
            None,
            0.95,
        ),
        ("adobe-launch", "tag_manager", "script_src", re.compile(r"assets\.adobedtm\.com/"), None, 1.0),
        (
            "tealium",
            "tag_manager",
            "script_src",
            re.compile(r"tags\.tiqcdn\.com/utag/[^/]+/[^/]+/[^/]+/utag\.js"),
            re.compile(r"tags\.tiqcdn\.com/utag/([^/]+/[^/]+/[^/]+)/utag\.js"),
            1.0,
        ),
        (
            "segment",
            "tag_manager",
            "script_src",
            re.compile(r"cdn\.segment\.com/analytics\.js/v1/[^/]+/analytics\.min\.js"),
            re.compile(r"cdn\.segment\.com/analytics\.js/v1/([^/]+)/analytics\.min\.js"),
            1.0,
        ),
        ("ensighten", "tag_manager", "script_src", re.compile(r"nexus\.ensighten\.com/"), None, 1.0),
        (
            "matomo-tag-manager",
            "tag_manager",
            "script_src",
            re.compile(r"/js/container_([a-zA-Z0-9_-]+)\.js"),
            None,
            1.0,
        ),
        ("commanders-act", "tag_manager", "script_src", re.compile(r"cdn\.tagcommander\.com/[^/]+/"), None, 1.0),
        (
            "klaviyo",
            "pixel",
            "script_src",
            # Also matches the JSON-escaped form (``klaviyo.com\/onsite\/js\/``) Shopify inlines.
            re.compile(r"klaviyo\.com\\?/onsite\\?/js\\?/klaviyo\.js\?company_id=([A-Za-z0-9]+)"),
            None,
            1.0,
        ),
        # Web analytics
        ("ga4", "analytics", "script_src", re.compile(r"googletagmanager\.com/gtag/js\?id=(G-[A-Z0-9]+)"), None, 1.0),
        (
            "universal-analytics",
            "analytics",
            "script_src",
            re.compile(r"google-analytics\.com/analytics\.js"),
            None,
            0.9,
        ),
        ("universal-analytics", "analytics", "script_src", re.compile(r"google-analytics\.com/ga\.js"), None, 0.9),
        (
            "google-ads",
            "analytics",
            "script_src",
            re.compile(r"googletagmanager\.com/gtag/js\?id=(AW-[A-Z0-9]+)"),
            None,
            1.0,
        ),
        (
            "floodlight",
            "analytics",
            "script_src",
            re.compile(r"googletagmanager\.com/gtag/js\?id=(DC-[A-Z0-9]+)"),
            None,
            1.0,
        ),
        ("adobe-analytics", "analytics", "script_src", re.compile(r"(s_code|AppMeasurement)\.js"), None, 0.95),
        ("matomo", "analytics", "script_src", re.compile(r"(matomo|piwik)\.js"), None, 1.0),
        ("plausible", "analytics", "script_src", re.compile(r"plausible\.io/js/script\.js"), None, 1.0),
        ("fathom", "analytics", "script_src", re.compile(r"cdn\.usefathom\.com/script\.js"), None, 1.0),
        ("heap", "analytics", "script_src", re.compile(r"cdn\.heapanalytics\.com"), None, 1.0),
        ("mixpanel", "analytics", "script_src", re.compile(r"cdn\.mxpnl\.com/libs/mixpanel-.*\.min\.js"), None, 1.0),
        ("amplitude", "analytics", "script_src", re.compile(r"cdn\.amplitude\.com/"), None, 1.0),
        ("snowplow", "analytics", "script_src", re.compile(r"(sp\.js|cf\.snplow\.net)"), None, 1.0),
        ("hotjar", "analytics", "script_src", re.compile(r"static\.hotjar\.com/c/hotjar-([0-9]+)\.js"), None, 1.0),
        ("clarity", "analytics", "script_src", re.compile(r"clarity\.ms/tag/([a-zA-Z0-9]+)"), None, 1.0),
        (
            "cloudflare-analytics",
            "analytics",
            "script_src",
            re.compile(r"static\.cloudflareinsights\.com/beacon\.min\.js"),
            None,
            1.0,
        ),
        (
            "simple-analytics",
            "analytics",
            "script_src",
            re.compile(r"scripts\.simpleanalyticscdn\.com/latest\.js"),
            None,
            1.0,
        ),
        ("umami", "analytics", "script_src", re.compile(r"(analytics\.umami\.is|umami\.is)/script\.js"), None, 1.0),
        # Marketing pixels
        ("meta-pixel", "pixel", "script_src", re.compile(r"connect\.facebook\.net/.*/fbevents\.js"), None, 1.0),
        (
            "linkedin-insight",
            "pixel",
            "script_src",
            re.compile(r"snap\.licdn\.com/li\.lms-analytics/insight\.min\.js"),
            None,
            1.0,
        ),
        ("twitter-pixel", "pixel", "script_src", re.compile(r"static\.ads-twitter\.com/uwt\.js"), None, 1.0),
        ("tiktok-pixel", "pixel", "script_src", re.compile(r"analytics\.tiktok\.com/i18n/pixel/events\.js"), None, 1.0),
        ("pinterest-tag", "pixel", "script_src", re.compile(r"s\.pinimg\.com/ct/core\.js"), None, 1.0),
        ("reddit-pixel", "pixel", "script_src", re.compile(r"www\.redditstatic\.com/ads/pixel\.js"), None, 1.0),
        # A/B testing
        ("optimizely", "ab_test", "script_src", re.compile(r"cdn\.optimizely\.com/js/([a-zA-Z0-9]+)\.js"), None, 1.0),
        ("vwo", "ab_test", "script_src", re.compile(r"dev\.visualwebsiteoptimizer\.com/"), None, 1.0),
        (
            "google-optimize",
            "ab_test",
            "script_src",
            re.compile(r"optimize\.google\.com/optimize\.js\?id=(OPT-[A-Z0-9]+)"),
            None,
            1.0,
        ),
        ("ab-tasty", "ab_test", "script_src", re.compile(r"try\.abtasty\.com/([a-zA-Z0-9_-]+)\.js"), None, 1.0),
        ("convert", "ab_test", "script_src", re.compile(r"cdn-3\.convertexperiments\.com/"), None, 1.0),
    ]

    _NOSCRIPT_PATTERNS: list[tuple[str, str, str, re.Pattern[str], re.Pattern[str] | None, float]] = [
        (
            "gtm",
            "tag_manager",
            "noscript_iframe",
            re.compile(r"googletagmanager\.com/ns\.html\?id=(GTM-[A-Z0-9]+)"),
            None,
            0.95,
        ),
    ]

    _INLINE_PATTERNS: list[tuple[str, str, str, re.Pattern[str], re.Pattern[str] | None, float]] = [
        ("ga4", "analytics", "inline_js", re.compile(r"gtag\(['\"]config['\"],\s*['\"](G-[A-Z0-9]+)['\"]"), None, 0.95),
        ("ga4", "analytics", "inline_js", re.compile(r"dataLayer\.push\(\{[^}]*['\"]gtag\.config['\"]"), None, 0.7),
        (
            "universal-analytics",
            "analytics",
            "inline_js",
            re.compile(r"ga\(['\"]create['\"],\s*['\"](UA-\d+-\d+)['\"]"),
            None,
            0.95,
        ),
        ("universal-analytics", "analytics", "inline_js", re.compile(r"_gaq\.push"), None, 0.8),
        ("meta-pixel", "pixel", "inline_js", re.compile(r"fbq\(['\"]init['\"],\s*['\"](\d+)['\"]"), None, 0.95),
        ("meta-pixel", "pixel", "inline_js", re.compile(r"fbq\(['\"]track['\"]"), None, 0.8),
        ("adobe-analytics", "analytics", "inline_js", re.compile(r"s\.t\(\)"), None, 0.9),
        ("adobe-analytics", "analytics", "inline_js", re.compile(r"s\.tl\(\)"), None, 0.9),
        ("adobe-analytics", "analytics", "inline_js", re.compile(r"s_account\s*="), None, 0.85),
        ("matomo", "analytics", "inline_js", re.compile(r"_paq\.push"), None, 0.9),
        ("heap", "analytics", "inline_js", re.compile(r"heap\.load\(['\"]([^'\"]+)['\"]\)"), None, 0.95),
        ("mixpanel", "analytics", "inline_js", re.compile(r"mixpanel\.init\(['\"]([^'\"]+)['\"]"), None, 0.95),
        ("amplitude", "analytics", "inline_js", re.compile(r"amplitude\.getInstance\(\)\.init"), None, 0.9),
        ("snowplow", "analytics", "inline_js", re.compile(r"snowplow\(['\"]newTracker['\"]"), None, 0.9),
        ("segment", "tag_manager", "inline_js", re.compile(r"analytics\.load\(['\"]([^'\"]+)['\"]\)"), None, 0.95),
        ("twitter-pixel", "pixel", "inline_js", re.compile(r"twq\(['\"]init['\"],\s*['\"]([^'\"]+)['\"]"), None, 0.95),
        ("tiktok-pixel", "pixel", "inline_js", re.compile(r"ttq\.load\(['\"]([^'\"]+)['\"]"), None, 0.95),
        (
            "pinterest-tag",
            "pixel",
            "inline_js",
            re.compile(r"pintrk\(['\"]load['\"],\s*['\"]([^'\"]+)['\"]"),
            None,
            0.95,
        ),
        ("reddit-pixel", "pixel", "inline_js", re.compile(r"rdt\(['\"]init['\"],\s*['\"]([^'\"]+)['\"]"), None, 0.95),
        ("linkedin-insight", "pixel", "inline_js", re.compile(r"_linkedin_partner_id\s*=\s*['\"]?(\d+)"), None, 0.95),
        ("vwo", "ab_test", "inline_js", re.compile(r"_vwo_code"), None, 0.9),
        ("optimizely", "ab_test", "inline_js", re.compile(r"window\['optimizelyData'\]"), None, 0.7),
    ]

    _COOKIE_PATTERNS: list[tuple[str, str, str, re.Pattern[str], re.Pattern[str] | None, float]] = [
        ("universal-analytics", "analytics", "cookie", re.compile(r"_ga=[^;]+"), re.compile(r"(_ga=[^;]+)"), 0.7),
        ("universal-analytics", "analytics", "cookie", re.compile(r"_gid=[^;]+"), re.compile(r"(_gid=[^;]+)"), 0.7),
        ("adobe-analytics", "analytics", "cookie", re.compile(r"s_cc=[^;]+"), re.compile(r"(s_cc=[^;]+)"), 0.7),
    ]

    def __init__(self) -> None:
        # Compile all patterns eagerly
        self._script_patterns = self._SCRIPT_PATTERNS
        self._noscript_patterns = self._NOSCRIPT_PATTERNS
        self._inline_patterns = self._INLINE_PATTERNS
        self._cookie_patterns = self._COOKIE_PATTERNS

    def detect(self, response: FetchResponse) -> AnalyticsDetectionResult:
        """Detect all analytics vendors present in the response."""
        hits: list[AnalyticsHit] = []
        text = response.text
        headers = response.headers

        # 1. Script src patterns
        for vendor, category, evidence_type, pattern, id_pattern, confidence in self._script_patterns:
            for match in pattern.finditer(text):
                snippet = match.group(0)[:200]
                identifier = self._extract_identifier(match, id_pattern)
                hits.append(AnalyticsHit(vendor, category, identifier, evidence_type, snippet, confidence))

        # 2. Noscript iframe fallback
        for vendor, category, evidence_type, pattern, id_pattern, confidence in self._noscript_patterns:
            for match in pattern.finditer(text):
                snippet = match.group(0)[:200]
                identifier = self._extract_identifier(match, id_pattern)
                hits.append(AnalyticsHit(vendor, category, identifier, evidence_type, snippet, confidence))

        # 3. Inline JS markers
        for vendor, category, evidence_type, pattern, id_pattern, confidence in self._inline_patterns:
            for match in pattern.finditer(text):
                snippet = match.group(0)[:200]
                identifier = self._extract_identifier(match, id_pattern)
                hits.append(AnalyticsHit(vendor, category, identifier, evidence_type, snippet, confidence))

        # 4. Shopify Web Pixels config (``webPixelsConfigList``): Shopify's
        # Google & YouTube app and the Meta app load their tags from this JSON,
        # so the IDs never appear in a script src or a gtag('config') call.
        hits.extend(self._web_pixel_hits(text))

        # 5. Response headers / cookies
        # One field line at a time: a match must not run into another cookie.
        cookie_lines = header_lines(headers, "set-cookie")
        for vendor, category, evidence_type, pattern, id_pattern, confidence in self._cookie_patterns:
            for match in (found for line in cookie_lines for found in pattern.finditer(line)):
                snippet = match.group(0)[:200]
                identifier = self._extract_identifier(match, id_pattern)
                hits.append(AnalyticsHit(vendor, category, identifier, evidence_type, snippet, confidence))

        # Deduplicate by (vendor, identifier, evidence_type) — keep highest confidence
        seen: dict[tuple[str, str | None, str], AnalyticsHit] = {}
        for hit in hits:
            key = (hit.vendor, hit.identifier, hit.evidence_type)
            existing = seen.get(key)
            if existing is None or hit.confidence > existing.confidence:
                seen[key] = hit

        return AnalyticsDetectionResult(list(seen.values()))

    # Google tag ID prefixes found in a web-pixel ``google_tag_ids`` list.
    _GOOGLE_TAG_PREFIXES: dict[str, tuple[str, str]] = {
        "G": ("ga4", "analytics"),
        "AW": ("google-ads", "analytics"),
        "GT": ("google-tag", "tag_manager"),
        "GTM": ("gtm", "tag_manager"),
        "DC": ("floodlight", "pixel"),
    }
    _GOOGLE_TAG_ID = re.compile(r"\b(G|AW|GT|GTM|DC)-[A-Z0-9]+\b")
    _WEB_PIXELS_MARKER = "webPixelsConfigList"

    @classmethod
    def _web_pixel_configs(cls, text: str) -> Iterator[dict[str, Any]]:
        """Yield each decoded ``configuration`` object of Shopify's web-pixel list."""
        decoder = json.JSONDecoder()
        start = 0
        while True:
            index = text.find(cls._WEB_PIXELS_MARKER, start)
            if index < 0:
                return
            start = index + len(cls._WEB_PIXELS_MARKER)
            bracket = text.find("[", start, start + 20)
            if bracket < 0:
                continue
            try:
                entries, _ = decoder.raw_decode(text[bracket:])
            except ValueError:
                continue
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict):
                    config = cls._decode_nested(entry.get("configuration"))
                    if isinstance(config, dict):
                        yield config

    @classmethod
    def _decode_nested(cls, value: Any, depth: int = 0) -> Any:
        """Decode JSON that Shopify stores as strings inside strings (bounded depth)."""
        if depth > 4:
            return value
        if isinstance(value, str) and value[:1] in "{[":
            try:
                value = json.loads(value)
            except ValueError:
                return value
        if isinstance(value, dict):
            return {key: cls._decode_nested(item, depth + 1) for key, item in value.items()}
        if isinstance(value, list):
            return [cls._decode_nested(item, depth + 1) for item in value]
        return value

    @classmethod
    def _iter_values(cls, value: Any, key: str) -> Iterator[Any]:
        if isinstance(value, dict):
            for name, item in value.items():
                if name == key:
                    yield item
                yield from cls._iter_values(item, key)
        elif isinstance(value, list):
            for item in value:
                yield from cls._iter_values(item, key)

    def _web_pixel_hits(self, text: str) -> list[AnalyticsHit]:
        if self._WEB_PIXELS_MARKER not in text:
            return []
        hits: list[AnalyticsHit] = []
        for config in self._web_pixel_configs(text):
            for tag_ids in self._iter_values(config, "google_tag_ids"):
                for tag_id in tag_ids if isinstance(tag_ids, list) else [tag_ids]:
                    match = self._GOOGLE_TAG_ID.fullmatch(str(tag_id).strip())
                    if not match:
                        continue
                    vendor, category = self._GOOGLE_TAG_PREFIXES[match.group(1)]
                    hits.append(
                        AnalyticsHit(
                            vendor,
                            category,  # type: ignore[arg-type]
                            match.group(0),
                            "web_pixel_config",
                            f"webPixelsConfigList google_tag_ids {match.group(0)}",
                            0.95,
                        )
                    )
            if config.get("pixel_type") == "facebook_pixel" and str(config.get("pixel_id", "")).isdigit():
                pixel_id = str(config["pixel_id"])
                hits.append(
                    AnalyticsHit(
                        "meta-pixel",
                        "pixel",
                        pixel_id,
                        "web_pixel_config",
                        f"webPixelsConfigList facebook_pixel {pixel_id}",
                        0.95,
                    )
                )
        return hits

    @staticmethod
    def _extract_identifier(match: re.Match[str], id_pattern: re.Pattern[str] | None) -> str | None:
        """Extract identifier from a regex match."""
        if id_pattern is not None:
            id_match = id_pattern.search(match.group(0))
            if id_match:
                return id_match.group(1) if id_match.lastindex else id_match.group(0)
        # Fallback: if the main pattern has a capture group, use it
        if match.lastindex:
            return match.group(1)
        return None

    def get_supported_vendors(self) -> list[str]:
        """Return list of vendor slugs that this detector recognises."""
        vendors: set[str] = set()
        for patterns in (self._script_patterns, self._noscript_patterns, self._inline_patterns, self._cookie_patterns):
            for vendor, _, _, _, _, _ in patterns:
                vendors.add(vendor)
        return sorted(vendors)
