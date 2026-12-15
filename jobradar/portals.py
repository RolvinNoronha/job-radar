"""Job portals that must never be taken for an employer.

blocked_portals.json (next to companies.json) lists them: 'domains' are sites
that list other companies' jobs (builtin.com, naukri.com...), 'names' are
exact company names to block whatever their careers link (a portal running its
own board, like Built In on Greenhouse). A company matching either is never
added, never scanned, and a careers page never yields a job that links to one.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

FILE = Path(__file__).resolve().parent.parent / "blocked_portals.json"


@lru_cache(maxsize=1)
def _load(path: str = str(FILE)) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    p = Path(path)
    if not p.exists():
        return frozenset(), frozenset(), frozenset()
    data = json.loads(p.read_text(encoding="utf-8"))
    def hosts(key):
        return frozenset(d.strip().lower().removeprefix("www.") for d in data.get(key) or [] if d.strip())
    names = frozenset(_norm(n) for n in data.get("names") or [] if _norm(n))
    return hosts("domains"), names, hosts("allow")


def _under(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def host_of(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    return (urlparse(url if "//" in url else f"https://{url}").hostname or "").lower().removeprefix("www.")


def is_portal_url(url: str) -> bool:
    """Is this link on a job portal (or one of its subdomains)?"""
    host = host_of(url)
    if not host:
        return False
    domains, _, allow = _load()
    return _under(host, domains) and not _under(host, allow)


def is_portal_name(name: str) -> bool:
    return _norm(name) in _load()[1]


def is_portal_company(c: dict) -> bool:
    """A company row whose name, careers link, page slug or domain is a portal."""
    if is_portal_name(c.get("name") or ""):
        return True
    page = host_of(c.get("careers_url") or "")
    if page and _under(page, _load()[2]):
        return False                # its own careers site on the allow list (careers.olx.in)
    slug = c.get("slug") or ""
    return any(is_portal_url(u) for u in (c.get("careers_url") or "", c.get("domain") or "",
                                          slug if "." in slug else ""))
