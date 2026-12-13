"""Build data/trackers/trackers.json from public lists.

Sources (all free; non-commercial licences, see README "Credits"):
  * DuckDuckGo Tracker Radar  domain_map.json  -> which company (entity) owns a domain
  * Disconnect                services.json    -> which domains are tracking, and their category
  * EasyPrivacy               easyprivacy.txt  -> extra tracking domains (optional local file)

Tracker Radar's domain map lists *every* third-party domain it has seen, including
harmless CDNs, so on its own it is an ownership map, not a blocklist. A domain is
flagged `tracking: true` only when Disconnect or EasyPrivacy lists it.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.request
from pathlib import Path

TRACKER_RADAR_URL = "https://raw.githubusercontent.com/duckduckgo/tracker-radar/main/build-data/generated/domain_map.json"
DISCONNECT_URL = "https://raw.githubusercontent.com/disconnectme/disconnect-tracking-protection/master/services.json"
EASYPRIVACY_URL = "https://easylist.to/easylist/easyprivacy.txt"

# Disconnect categories that mean "this domain tracks". "Content" (CDNs, embeds) and
# "ConsentManagers" are deliberately excluded.
TRACKING_CATEGORIES = {"Advertising", "Analytics", "Social", "FingerprintingInvasive",
                       "FingerprintingGeneral", "Email", "EmailAggressive", "Cryptomining"}


def parse_disconnect(services: dict) -> dict[str, dict]:
    """services.json -> {domain: {"entity": name, "categories": [...]}}"""
    out: dict[str, dict] = {}
    for category, entries in services.get("categories", {}).items():
        for entry in entries:                       # {"EntityName": {"https://site/": ["d1", "d2"]}}
            for entity, sites in entry.items():
                for domains in sites.values():
                    if not isinstance(domains, list):   # skips flags such as "performance": "true"
                        continue
                    for d in domains:
                        rec = out.setdefault(d.lower(), {"entity": entity, "categories": []})
                        if category not in rec["categories"]:
                            rec["categories"].append(category)
    return out


_EP_RULE = re.compile(r"^\|\|([a-z0-9.-]+\.[a-z]{2,})\^(\$third-party)?$")


def parse_easyprivacy(text: str) -> set[str]:
    """Keep only plain domain rules (||domain^ or ||domain^$third-party).

    Path rules, element-hiding rules and exceptions (@@) are ignored: they cannot be
    reduced to "this whole domain is a tracker".
    """
    out = set()
    for line in text.splitlines():
        m = _EP_RULE.match(line.strip().lower())
        if m:
            out.add(m.group(1))
    return out


def build(radar: dict, disconnect: dict[str, dict], easyprivacy: set[str]) -> dict:
    domains: dict[str, dict] = {}
    for d, info in radar.items():
        domains[d.lower()] = {"entity": info.get("displayName") or info.get("entityName") or "",
                              "categories": [], "tracking": False, "sources": ["tracker-radar"]}
    for d, info in disconnect.items():
        rec = domains.setdefault(d, {"entity": info["entity"], "categories": [], "tracking": False, "sources": []})
        rec["entity"] = rec["entity"] or info["entity"]
        rec["categories"] = info["categories"]
        rec["tracking"] = bool(TRACKING_CATEGORIES & set(info["categories"]))
        rec["sources"].append("disconnect")
    for d in easyprivacy:
        rec = domains.setdefault(d, {"entity": "", "categories": [], "tracking": False, "sources": []})
        rec["tracking"] = True
        rec["sources"].append("easyprivacy")
    return {"meta": {"built": dt.date.today().isoformat(), "n_domains": len(domains),
                     "n_tracking": sum(1 for r in domains.values() if r["tracking"]),
                     "sources": {"tracker-radar": len(radar), "disconnect": len(disconnect),
                                 "easyprivacy": len(easyprivacy)}},
            "domains": domains}


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "t2i-research-tool"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def fetch(out_path: Path, easyprivacy_file: Path | None = None) -> dict:
    """Download the lists and write trackers.json. EasyPrivacy is best-effort."""
    radar = json.loads(_get(TRACKER_RADAR_URL))
    disconnect = parse_disconnect(json.loads(_get(DISCONNECT_URL)))
    if easyprivacy_file and easyprivacy_file.exists():
        ep_text = easyprivacy_file.read_text(encoding="utf-8", errors="replace")
    else:
        try:
            ep_text = _get(EASYPRIVACY_URL).decode("utf-8", "replace")
        except Exception as e:                      # network block: continue without it
            print(f"  note: EasyPrivacy not downloaded ({e}); continuing with the other two lists")
            ep_text = ""
    data = build(radar, disconnect, parse_easyprivacy(ep_text))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    return data["meta"]
