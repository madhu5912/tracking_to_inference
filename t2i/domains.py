"""Domain helpers: registrable domain ("site") of a host, and the tracker/entity list.

"Third party" in this project means: the request's registrable domain differs
from the page's registrable domain AND is not one of the site's declared
first-party domains (sites.csv, column first_party_domains).
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import tldextract

# suffix_list_urls=() -> use the Public Suffix List snapshot bundled with tldextract.
# This keeps results reproducible and means no network request is made at import time.
_EXTRACT = tldextract.TLDExtract(suffix_list_urls=())


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def site_of(host_or_url: str) -> str:
    """Registrable domain (eTLD+1), e.g. www.shop.example.co.uk -> example.co.uk."""
    host = host_of(host_or_url) if "://" in host_or_url else host_or_url.lower().split(":")[0]
    ext = _EXTRACT(host)
    # top_domain_under_public_suffix replaced registered_domain in tldextract 5.3.
    reg = (ext.top_domain_under_public_suffix if hasattr(ext, "top_domain_under_public_suffix")
           else ext.registered_domain)
    if reg:
        return reg
    # Unknown suffix (e.g. the demo's *.test hosts) or bare IP: fall back to the last two labels.
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


class TrackerList:
    """domain -> {entity, categories, sources}. Built by `python -m t2i fetch-trackers`."""

    def __init__(self, path: Path | None):
        self.map: dict[str, dict] = {}
        self.meta: dict = {}
        if path and Path(path).exists():
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            self.map = data.get("domains", {})
            self.meta = data.get("meta", {})

    def lookup(self, host: str) -> dict | None:
        """Match the host or any parent domain (a.b.tracker.com matches tracker.com)."""
        labels = host.lower().split(".")
        for i in range(len(labels) - 1):
            hit = self.map.get(".".join(labels[i:]))
            if hit:
                return hit
        return None

    def entity(self, host: str) -> str:
        """Company that owns the host; falls back to the registrable domain when unknown."""
        hit = self.lookup(host)
        return hit["entity"] if hit and hit.get("entity") else site_of(host)

    def is_known_tracker(self, host: str) -> bool:
        """True when a blocklist (Disconnect / EasyPrivacy) classes the domain as tracking."""
        hit = self.lookup(host)
        return bool(hit and hit.get("tracking"))
