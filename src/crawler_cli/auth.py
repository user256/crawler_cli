from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlparse


AuthType = Literal["basic", "bearer", ""]


@dataclass(slots=True)
class AuthConfig:
    auth_type: AuthType = ""
    username: str = ""
    password: str = ""
    token: str = ""
    domain: str = ""
    """An explicit ``host[:port]`` for everything here.  Without one, the
    credentials go to the sites of the run's seeds (``backends.seed_scope``)."""
    custom_headers: dict[str, str] = field(default_factory=dict)
    headers_domain: str = ""
    """The one ``host[:port]`` for ``custom_headers`` alone (``--header``)."""

    def __post_init__(self) -> None:
        if str(self.auth_type) == "digest":
            raise ValueError(
                "HTTP Digest authentication is not supported. "
                "Use --auth-type basic or bearer; Digest is never downgraded to Basic."
            )

    @property
    def enabled(self) -> bool:
        if self.auth_type == "bearer" and self.token:
            return True
        if self.auth_type == "basic" and self.username and self.password:
            return True
        return bool(self.custom_headers)

    def applies_to(self, url: str) -> bool:
        """Whether ``custom_headers`` are in scope for *url*."""
        scope = self.headers_domain or self.domain
        return self.enabled and (not scope or urlparse(url).netloc.lower() == scope.lower())

    def applies_to_domain(self, url: str) -> bool:
        return urlparse(url).netloc.lower() == self.domain.lower()

    def authorization(self) -> str:
        """The ``Authorization`` value of the bearer or basic credentials, or empty."""
        if self.auth_type == "bearer" and self.token:
            return f"Bearer {self.token}"
        basic = self.basic_credentials()
        return "Basic " + base64.b64encode(":".join(basic).encode()).decode("ascii") if basic else ""

    def auth_headers(self) -> dict[str, str]:
        headers = dict(self.custom_headers)
        if self.auth_type == "bearer" and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def basic_credentials(self) -> tuple[str, str] | None:
        if self.auth_type == "basic" and self.username and self.password:
            return self.username, self.password
        return None
