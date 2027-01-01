# Ticket 436: small request-identity gaps

**Status:** proposed · **Priority:** P3

1. `--header 'authorization: X'` (lowercase) with bearer auth sends two values: `AuthConfig.auth_headers` adds
   `Authorization` beside the differently cased key.
2. `--cookies-file` expiry is discarded (`cookies._parse_netscape_scoped` and `_parse_json_scoped`), so expired
   cookies are still sent.
3. `exposure_inventory.registrable_domain` returns `0.1` for `10.0.0.1`, although its docstring says an IP literal
   gives `None`. `backends._same_site` works around it; `derive_candidate_hosts` and the HSTS preload assessment in
   `transport_security.py` do not.
4. Obscura fetch mode takes one `--user-agent` for everything it loads, so a `--header` User-Agent scoped to the
   seed host also reaches other hosts' resources (documented in the README).

## Acceptance

- [ ] One `Authorization` value is sent whatever the letter case.
- [ ] Expired cookies are not sent.
- [ ] IP literals have no registrable domain.
- [ ] Obscura's behaviour is scoped, or remains documented if the binary cannot do it.
