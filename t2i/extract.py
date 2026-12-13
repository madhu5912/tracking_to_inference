"""Payload extractor: turn raw captures into one row per third-party request, with a tier.

Tiers (the project's core measurement):
    T1  third-party request that does not reveal which page was viewed
    T2  reveals the page (URL path, title or search term) but carries no persistent identifier
        (the third party still sees the visitor's IP address)
    T3  reveals the page AND carries a persistent identifier

How "reveals the page" is decided: we know the page's real URL, title and search term, so we
look for them inside everything the request sent (query string, body, Referer), after undoing
URL-encoding, JSON nesting and base64. This is a ground-truth match, not a guess from
parameter names, so it works for trackers we have never seen before.

How "persistent identifier" is decided (all three must hold):
    1. the value looks like an ID (long enough, ID-like characters, not just a timestamp)
    2. it is stored in the browser (a cookie or web storage value contains it), or it was sent
       in a Cookie header to the third party
    3. it is NOT the same in two different fresh browser profiles (that would be a site or
       account ID such as "G-XXXX", not a visitor ID)
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

import pandas as pd

from .config import Config
from .domains import TrackerList, host_of, site_of

SEARCH_KEYS = {"q", "query", "s", "search", "keyword", "keywords", "recherche", "term", "k"}
# Parameter names that usually carry a description of the page or the action taken on it.
EVENT_KEYS = {"ev", "event", "en", "ea", "ec", "el", "content_name", "content_category", "content_type",
              "search_term", "search_string", "item_name", "category", "kw", "keywords", "topic", "section"}
ID_CHARS = re.compile(r"^[A-Za-z0-9._\-:|~=]{8,200}$")
EPOCH = re.compile(r"^1[5-9]\d{8}(\d{3})?$")            # 10- or 13-digit Unix time
B64 = re.compile(r"^[A-Za-z0-9+/_\-]{16,}={0,2}$")
MAX_VALUE = 4000                                          # ignore absurdly long values (images, blobs)


# ------------------------------------------------------------------ decoding
def _flatten(obj, prefix=""):
    """Yield (dotted_key, leaf_value_as_text) for nested JSON."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _flatten(v, f"{prefix}[{i}]")
    elif obj is not None:
        yield prefix, str(obj)


def _try_json(text: str):
    t = text.strip()
    if t[:1] in "{[" and t[-1:] in "}]":
        try:
            return json.loads(t)
        except ValueError:
            return None
    return None


def _try_b64(text: str) -> str | None:
    if not B64.match(text):
        return None
    try:
        raw = base64.b64decode(text.replace("-", "+").replace("_", "/") + "=" * (-len(text) % 4), validate=False)
        out = raw.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    printable = sum(ch.isprintable() for ch in out) / max(len(out), 1)
    return out if printable > 0.9 and len(out) >= 8 else None


def expand(key: str, value: str, depth: int = 0):
    """Yield (key, decoded_value) for a value and everything nested or encoded inside it."""
    value = value[:MAX_VALUE]
    yield key, value
    if depth >= 3:
        return
    dec = unquote(value)
    if dec != value:
        yield from expand(key, dec, depth + 1)
        return                                             # the decoded branch covers the rest
    js = _try_json(value)
    if js is not None:
        for k, v in _flatten(js, key):
            yield from expand(k, v, depth + 1)
        return
    b = _try_b64(value)
    if b:
        yield from expand(key + "~b64", b, depth + 1)


def request_fields(entry: dict) -> list[tuple[str, str]]:
    """Everything a HAR request sent, as decoded (key, value) pairs."""
    req = entry["request"]
    out: list[tuple[str, str]] = []
    parts = urlsplit(req["url"])
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        out.extend(expand(k, v))
    if len(parts.path) > 1:
        out.extend(expand("~path", parts.path))            # some trackers put data in the path
    post = (req.get("postData") or {}).get("text") or ""
    if post:
        js = _try_json(post)
        if js is not None:
            for k, v in _flatten(js):
                out.extend(expand(k, v))
        elif "=" in post and "\n" not in post[:2000]:
            for k, v in parse_qsl(post[:20000], keep_blank_values=True):
                out.extend(expand(k, v))
        else:
            out.extend(expand("~body", post))
    for h in req.get("headers", []):
        if h["name"].lower() == "referer":
            out.extend(expand("~referer", h["value"]))
    return out


# ------------------------------------------------------------- page matching
def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def page_needles(url: str, final_url: str, titles: list[str]) -> dict[str, list[str]]:
    """The strings that, if found in a request, prove it reveals this page."""
    needles = {"url": [], "title": [], "search": []}
    for u in {url, final_url or url}:
        p = urlsplit(u)
        path = p.path.rstrip("/")
        if len(path) >= 4:                                 # "/" and very short paths identify nothing
            needles["url"].append(_norm(unquote(path)))
        for k, v in parse_qsl(p.query):
            if k.lower() in SEARCH_KEYS and len(v) >= 3:
                needles["search"].append(_norm(v))
    for t in titles:
        t = _norm(t or "")
        if len(t) >= 8:
            needles["title"].append(t)
            # Sites append their name ("Depression | City Hospital"); the first part is the page-specific bit.
            head = re.split(r"\s[|\-–—:]\s", t)[0]
            if len(head) >= 8 and head != t:
                needles["title"].append(head)
    return {k: sorted(set(v), key=len, reverse=True) for k, v in needles.items()}


def match_fields(fields: list[tuple[str, str]], needles: dict[str, list[str]]) -> list[dict]:
    """Return what the third party received about the page: [{kind, key, value}]."""
    received, seen = [], set()
    for key, value in fields:
        nv = _norm(unquote_plus(value))
        kind = next((kd for kd in ("url", "search", "title") if any(n in nv for n in needles[kd])), None)
        if kind is None:
            last = re.split(r"[.\[]", key)[-1].lower()
            if last in EVENT_KEYS and 3 <= len(value) <= 200 and re.search(r"[A-Za-zÀ-ÿ]{3}", value):
                kind = "event"
        if kind and (kind, nv) not in seen:
            seen.add((kind, nv))
            received.append({"kind": kind, "key": key, "value": value[:400]})
    return received


# --------------------------------------------------------------- identifiers
def looks_like_id(value: str) -> bool:
    if not ID_CHARS.match(value) or EPOCH.match(value):
        return False
    digits = sum(ch.isdigit() for ch in value)
    if digits == 0 and len(value) < 16:                    # short all-letter strings are usually words
        return False
    return len(set(value)) >= 5                            # "00000000", "aaaaaaaa" are not IDs


def stored_values(step: dict) -> list[str]:
    """Cookie and web-storage values present in the profile during this step."""
    vals = [c.get("value", "") for c in step.get("cookies", [])]
    for origin in (step.get("storage") or {}).values():
        vals += list(origin.get("local", {}).values()) + list(origin.get("session", {}).values())
    return [v for v in vals if isinstance(v, str) and len(v) >= 8]


def candidate_ids(entry: dict, fields: list[tuple[str, str]], stored: list[str]) -> list[str]:
    ids = set()
    for _, v in fields:
        if looks_like_id(v) and any(v in s or s in v for s in stored):
            ids.add(v)
    for c in entry["request"].get("cookies", []):          # third-party cookies sent with the request
        if looks_like_id(c.get("value", "")):
            ids.add(c["value"])
    return sorted(ids)


# ------------------------------------------------------------------ main loop
def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def extract_all(cfg: Config) -> pd.DataFrame:
    sites, trackers = cfg.sites(), TrackerList(cfg.path("trackers"))
    rows = []
    for vfile in sorted((cfg.out / "raw").glob("*/*/visit.json")):
        visit = json.loads(vfile.read_text(encoding="utf-8"))
        har_file = vfile.parent / "capture.har"
        if not har_file.exists():
            continue
        entries = json.loads(har_file.read_text(encoding="utf-8"))["log"]["entries"]
        steps = visit["steps"]
        starts = [s["t_start_ms"] for s in steps]
        ctx = [None] * len(steps)                           # per-step lookups, built lazily
        for e in entries:
            t = _ms(e["startedDateTime"])
            idx = max((i for i, s in enumerate(starts) if t >= s - 50), default=None)   # 50 ms clock slack
            if idx is None:
                continue
            step = steps[idx]
            if step["status"] != "ok":
                continue
            site = sites[step["site_id"]]
            first_party = {site_of(site.domain), site_of(step.get("final_url") or step["url"]),
                           *map(site_of, site.first_party_domains)}
            req_host = host_of(e["request"]["url"])
            if not req_host or site_of(req_host) in first_party or not e["request"]["url"].startswith("http"):
                continue
            if ctx[idx] is None:
                ctx[idx] = (page_needles(step["url"], step.get("final_url", ""),
                                         [step.get("title", ""), step.get("title_before_choice", "")]),
                            stored_values(step))
            needles, stored = ctx[idx]
            fields = request_fields(e)
            received = match_fields(fields, needles)
            click = step["consent"].get("t_click_ms")
            rows.append({
                "kind": visit["kind"], "visit_id": visit["visit_id"], "persona": visit.get("persona", ""),
                "state": visit["state"], "repeat": visit.get("repeat", 1), "step": idx,
                "page_id": step["page_id"], "site_id": step["site_id"], "site_group": site.group,
                "province": site.province, "category": step["category"],
                # phase: was this request sent before or after the consent click? "na" = no click happened
                "phase": "na" if not click else ("post" if t >= click else "pre"),
                "consent_status": step["consent"]["status"], "banner": step["consent"]["banner"],
                "t_ms": t, "method": e["request"]["method"], "req_host": req_host, "req_site": site_of(req_host),
                "entity": trackers.entity(req_host), "known_tracker": trackers.is_known_tracker(req_host),
                "reveals_url": any(r["kind"] == "url" for r in received),
                "reveals_title": any(r["kind"] == "title" for r in received),
                "reveals_search": any(r["kind"] == "search" for r in received),
                "received": received, "ids": candidate_ids(e, fields, stored),
                "request_url": e["request"]["url"][:500],
            })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    # Rule 3: a value seen in two different browser profiles is not a visitor identifier.
    profiles = defaultdict(set)
    for vid, ids in zip(df["visit_id"], df["ids"]):
        for v in ids:
            profiles[v].add(vid)
    constants = {v for v, p in profiles.items() if len(p) >= 2}
    df["ids"] = df["ids"].map(lambda ids: [v for v in ids if v not in constants])
    df["has_id"] = df["ids"].map(bool)
    df["page_revealing"] = df[["reveals_url", "reveals_title", "reveals_search"]].any(axis=1)
    df["tier"] = "T1"
    df.loc[df["page_revealing"], "tier"] = "T2"
    df.loc[df["page_revealing"] & df["has_id"], "tier"] = "T3"
    return df


def fingerprinting(cfg: Config) -> pd.DataFrame:
    """Stretch goal T4: which third-party scripts called fingerprinting-prone APIs."""
    sites, rows = cfg.sites(), []
    for vfile in sorted((cfg.out / "raw").glob("*/*/visit.json")):
        visit = json.loads(vfile.read_text(encoding="utf-8"))
        for step in visit["steps"]:
            page_site = site_of(sites[step["site_id"]].domain)
            for call in step.get("fingerprint_calls", []):
                host = host_of(call.get("script", ""))
                if host and site_of(host) != page_site:
                    rows.append({"visit_id": visit["visit_id"], "site_id": step["site_id"], "state": visit["state"],
                                 "page_id": step["page_id"], "script_site": site_of(host), "api": call["api"]})
    df = pd.DataFrame(rows, columns=["visit_id", "site_id", "state", "page_id", "script_site", "api"])
    return df.value_counts().rename("calls").reset_index() if len(df) else df.assign(calls=[])


def save(df: pd.DataFrame, path: Path):
    """Write the request table. List columns are stored as JSON text so the CSV round-trips."""
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for col in ("received", "ids"):
        out[col] = out[col].map(json.dumps)
    out.to_csv(path, index=False)


def load(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, keep_default_na=False)
    for col in ("received", "ids"):
        df[col] = df[col].map(json.loads)
    return df


def visits_table(cfg: Config) -> pd.DataFrame:
    """One row per page load attempted (including blocked and failed ones)."""
    rows = []
    for vfile in sorted((cfg.out / "raw").glob("*/*/visit.json")):
        visit = json.loads(vfile.read_text(encoding="utf-8"))
        for i, s in enumerate(visit["steps"]):
            rows.append({"kind": visit["kind"], "visit_id": visit["visit_id"], "persona": visit.get("persona", ""),
                         "state": visit["state"], "repeat": visit.get("repeat", 1), "step": i,
                         "page_id": s["page_id"], "site_id": s["site_id"], "category": s["category"],
                         "status": s["status"], "http_status": s.get("http_status"),
                         "banner": s["consent"]["banner"], "consent_status": s["consent"]["status"],
                         "consent_how": s["consent"]["how"], "error": s.get("error", "")})
    return pd.DataFrame(rows)
