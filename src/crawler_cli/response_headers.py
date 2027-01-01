"""Response headers that survive a server repeating a field (ticket 433).

The public shape stays ``dict[str, str]``. A repeated list-valued field is
combined with ", " (RFC 9110 section 5.3). The few consumers that need the
separate field lines read them through :func:`header_lines`; the lines live
only in memory and are never serialised.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# Fields where a comma-joined value would be wrong or unreadable, so the dict
# keeps the first one. ``set-cookie`` must never be comma-joined. A field that a
# report counts or checks for conflicts does not belong here:
# ``strict-transport-security`` and ``content-length`` stay joined.
_FIRST_VALUE_ONLY = frozenset(
    {
        "age",
        "cf-mitigated",
        "content-location",
        "content-range",
        "content-type",
        "date",
        "etag",
        "expires",
        "last-modified",
        "location",
        "ratelimit-remaining",
        "ratelimit-reset",
        "retry-after",
        "set-cookie",
        "x-canonical",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
    }
)

# Fields whose line boundaries carry meaning for a parser.
_LINES_KEPT = frozenset({"set-cookie", "x-robots-tag"})


class ResponseHeaders(dict[str, str]):
    """A header ``dict``, read case-insensitively, that remembers selected repeated field lines."""

    def __init__(self, pairs: Iterable[tuple[str, str]] = ()) -> None:
        super().__init__()
        self._lines: dict[str, list[str]] = {}
        names: dict[str, str] = {}
        for name, value in pairs:
            lowered = name.lower()
            if lowered in _LINES_KEPT:
                self._lines.setdefault(lowered, []).append(value)
            if lowered not in names:
                names[lowered] = name
                self[name] = value
            elif lowered not in _FIRST_VALUE_ONLY:
                self[names[lowered]] += f", {value}"
            elif lowered == "x-canonical" and not self[names[lowered]]:
                # One URL only (ticket 433): the first line that has one.
                self[names[lowered]] = value

    def _key(self, name: str) -> str:
        """The stored spelling of *name*; servers and backends differ in case."""
        if dict.__contains__(self, name):
            return name
        lowered = name.lower()
        return next((key for key in self if key.lower() == lowered), name)

    def __getitem__(self, name: str) -> str:
        return super().__getitem__(self._key(name))

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and dict.__contains__(self, self._key(name))

    def get(self, name: str, default: Any = None) -> Any:
        return super().get(self._key(name), default)

    @classmethod
    def with_lines(cls, headers: Mapping[str, str], name: str, lines: list[str]) -> ResponseHeaders:
        """*headers* with the separate field lines of *name* restored."""
        restored = cls(headers.items())
        restored._lines[name.lower()] = list(lines)
        return restored


def header_lines(headers: Mapping[str, Any], name: str) -> list[str]:
    """Every field line received for *name*, or the stored value if lines were not kept."""
    lowered = name.lower()
    if isinstance(headers, ResponseHeaders) and lowered in headers._lines:
        return list(headers._lines[lowered])
    return [str(value) for key, value in headers.items() if str(key).lower() == lowered and value]
