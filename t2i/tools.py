"""Supporting tools: validation against a manual audit, label agreement, release data set,
CNAME-cloaking check and a helper that builds classifier training text."""
from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path

import pandas as pd
from sklearn.metrics import cohen_kappa_score

from .analyze import state_view
from .config import Config
from .domains import TrackerList, host_of, site_of


# ------------------------------------------------------- extractor validation
def validate_against_audit(cfg: Config, req: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Compares the extractor with a human audit done in browser DevTools.

    data/manual_audit.csv has one row per (page_id, state, third-party domain) that the auditor
    saw, with two 0/1 judgements: reveals_page and has_identifier. Returns (metrics, disagreements).
    """
    audit = pd.read_csv(cfg.path("manual_audit"), comment="#", keep_default_na=False)
    audit["req_site"] = audit["third_party_domain"].map(site_of)
    sv = state_view(req)
    tool = (sv.groupby(["page_id", "state", "req_site"])
            .agg(tool_reveals=("page_revealing", "max"), tool_id=("tier", lambda s: (s == "T3").any()))
            .reset_index())
    m = audit.merge(tool, how="outer", on=["page_id", "state", "req_site"], indicator=True)
    # Only judge page/state pairs the auditor actually covered.
    covered = set(zip(audit["page_id"], audit["state"]))
    m = m[[(p, s) in covered for p, s in zip(m["page_id"], m["state"])]].copy()
    for col in ("reveals_page", "has_identifier"):
        m[col] = pd.to_numeric(m[col], errors="coerce").fillna(0).astype(int).astype(bool)
    for col in ("tool_reveals", "tool_id"):
        m[col] = m[col].fillna(False).astype(bool)
    m["audit_t3"] = m["reveals_page"] & m["has_identifier"]

    def prf(truth, pred, name):
        tp, fp, fn = (truth & pred).sum(), (~truth & pred).sum(), (truth & ~pred).sum()
        p = tp / (tp + fp) if tp + fp else float("nan")
        r = tp / (tp + fn) if tp + fn else float("nan")
        return {"measure": name, "tp": int(tp), "fp": int(fp), "fn": int(fn),
                "precision": round(p, 3), "recall": round(r, 3)}

    seen_by_audit, seen_by_tool = m["_merge"] != "right_only", m["_merge"] != "left_only"
    metrics = pd.DataFrame([
        prf(seen_by_audit, seen_by_tool, "third-party domain captured"),
        prf(m["reveals_page"], m["tool_reveals"], "page-revealing (T2 or T3)"),
        prf(m["audit_t3"], m["tool_id"], "page-revealing with identifier (T3)"),
    ])
    wrong = m[(m["reveals_page"] != m["tool_reveals"]) | (m["audit_t3"] != m["tool_id"])]
    return metrics, wrong[["page_id", "state", "req_site", "reveals_page", "tool_reveals", "audit_t3", "tool_id"]]


def label_agreement(cfg: Config) -> dict:
    """Cohen's kappa between the two annotators' page labels (pages.csv: label_a, label_b)."""
    pages = [p for p in cfg.pages().values() if p.label_a and p.label_b]
    if len(pages) < 2:
        return {"n": len(pages), "kappa": None, "note": "fill label_a and label_b in pages.csv"}
    a, b = [p.label_a for p in pages], [p.label_b for p in pages]
    agree = sum(x == y for x, y in zip(a, b))
    kappa = 1.0 if agree == len(pages) else float(cohen_kappa_score(a, b))
    disagreements = [p.page_id for p in pages if p.label_a != p.label_b]
    unresolved = [p.page_id for p in pages if p.category not in (p.label_a, p.label_b)]
    return {"n": len(pages), "raw_agreement": round(agree / len(pages), 3), "kappa": round(kappa, 3),
            "disagreements": disagreements, "final_label_matches_neither": unresolved}


# ----------------------------------------------------------------- release
def release(cfg: Config, req: pd.DataFrame) -> Path:
    """Write a shareable copy of the request table.

    Identifiers are replaced by salted hashes (same ID -> same hash, so linkage analysis still
    works, but the real value cannot be recovered or reused). Full request URLs are dropped
    because they can embed identifiers. Raw HAR files and cookies are never copied.
    """
    salt_file = cfg.root / (cfg.raw.get("release", {}).get("salt_file") or ".salt")
    if not salt_file.exists():
        salt_file.write_text(secrets.token_hex(32), encoding="utf-8")
    salt = salt_file.read_text(encoding="utf-8").strip()
    h = lambda v: "id_" + hashlib.sha256((salt + v).encode()).hexdigest()[:16]
    all_ids = sorted({v for ids in req["ids"] for v in ids}, key=len, reverse=True)

    def scrub(text: str) -> str:
        for v in all_ids:                       # an ID can also sit inside a received value
            if v in text:
                text = text.replace(v, h(v))
        return text

    out = req.drop(columns=["request_url", "t_ms"]).copy()
    out["ids"] = out["ids"].map(lambda ids: json.dumps([h(v) for v in ids]))
    out["received"] = out["received"].map(
        lambda rec: json.dumps([{**r, "value": scrub(r["value"])} for r in rec]))
    folder = cfg.out / "release"
    folder.mkdir(parents=True, exist_ok=True)
    out.to_csv(folder / "requests_release.csv", index=False)
    leaked = [v for v in all_ids if v in (folder / "requests_release.csv").read_text(encoding="utf-8")]
    if leaked:
        raise RuntimeError(f"release check failed: {len(leaked)} raw identifier(s) still present")
    return folder / "requests_release.csv"


# -------------------------------------------------- stretch: CNAME cloaking
def cname_check(cfg: Config, resolver=None) -> pd.DataFrame:
    """Find first-party subdomains that are really aliases (CNAME) of a third-party tracker.

    Such "cloaked" trackers look first-party to the browser and to our third-party filter.
    Needs live DNS, so run it on the same network as the crawl.
    """
    import dns.resolver
    resolver = resolver or dns.resolver.Resolver()
    trackers, sites, rows, seen = TrackerList(cfg.path("trackers")), cfg.sites(), [], set()
    for vfile in sorted((cfg.out / "raw").glob("*/*/visit.json")):
        visit = json.loads(vfile.read_text(encoding="utf-8"))
        har = vfile.parent / "capture.har"
        if not har.exists():
            continue
        site_ids = {s["site_id"] for s in visit["steps"]}
        own = {site_of(sites[s].domain): s for s in site_ids}
        for e in json.loads(har.read_text(encoding="utf-8"))["log"]["entries"]:
            host = host_of(e["request"]["url"])
            if not host or site_of(host) not in own or host in seen:
                continue
            seen.add(host)
            try:
                target = str(resolver.resolve(host, "CNAME")[0].target).rstrip(".").lower()
            except Exception:
                continue                        # no CNAME record: an ordinary first-party host
            if site_of(target) != site_of(host):
                rows.append({"site_id": own[site_of(host)], "first_party_host": host, "cname_target": target,
                             "target_entity": trackers.entity(target),
                             "target_is_known_tracker": trackers.is_known_tracker(target)})
    return pd.DataFrame(rows, columns=["site_id", "first_party_host", "cname_target", "target_entity",
                                       "target_is_known_tracker"])


# -------------------------------------------- helper: build training text
_NOT_FOUND = ("404", "not found", "page not found", "introuvable", "page non trouvée", "error")


def sample_domains(cfg: Config) -> set[str]:
    """Registrable domains of every crawled site, including the extra domains each site owns."""
    out: set[str] = set()
    for s in cfg.sites().values():
        out |= {site_of(s.domain), *map(site_of, s.first_party_domains)}
    return out


def build_training(cfg: Config, urls_csv: Path, out_csv: Path, playwright) -> int:
    """Visit labelled URLs (url,category) and save their URL + title + description as training text.

    Leakage guard: a training URL may not come from ANY site in the crawl sample (same registrable
    domain), not just from a crawled page. Otherwise the classifier could learn a site's URL and title
    template instead of the topic, and the held-out test on the crawl pages would be inflated.
    Pages that redirect to a home page or show an error are skipped, so they cannot carry a wrong label.
    """
    from urllib.parse import urlsplit
    urls = pd.read_csv(urls_csv, comment="#", keep_default_na=False)
    bad_cat = set(urls["category"]) - set(cfg.categories) - {"control"}
    if bad_cat:
        raise ValueError(f"unknown categories in {urls_csv}: {sorted(bad_cat)}")
    blocked = sample_domains(cfg)
    clash = [u for u in urls["url"] if site_of(u) in blocked]
    if clash:
        raise ValueError(f"{len(clash)} training URL(s) come from sites in the crawl sample; remove them: {clash[:5]}")
    dupes = urls["url"][urls["url"].duplicated()].tolist()
    if dupes:
        raise ValueError(f"duplicate training URLs: {dupes[:5]}")
    b = cfg.browser
    browser = playwright.chromium.launch(headless=True, executable_path=cfg.chrome_path,
                                         args=list(b.get("extra_args") or []))
    rows, skipped = [], []
    for r in urls.itertuples():
        page = browser.new_page()
        try:
            resp = page.goto(r.url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp else 0
            desc = page.evaluate("() => (document.querySelector('meta[name=description]') || {}).content || ''")
            title, src, dst = page.title(), urlsplit(r.url), urlsplit(page.url)
            if status >= 400 or any(k in title.lower() for k in _NOT_FOUND):
                skipped.append((r.url, f"HTTP {status} / title {title[:40]!r}"))
                continue
            if dst.path.strip("/") == "" and src.path.strip("/") != "":
                skipped.append((r.url, f"redirected to home page {page.url}"))
                continue
            if site_of(page.url) in blocked:
                skipped.append((r.url, f"redirected into a sample site {page.url}"))
                continue
            rows.append({"text": f"{dst.path} {dst.query} {title} {desc}".strip(), "category": r.category,
                         "source": r.url, "site": site_of(page.url)})
        except Exception as e:
            skipped.append((r.url, type(e).__name__))
        finally:
            page.close()
    browser.close()
    for u, why in skipped:
        print(f"  skipped {u}: {why}")
    df = pd.DataFrame(rows, columns=["text", "category", "source", "site"]).drop_duplicates("text")
    df.to_csv(out_csv, index=False)
    print("  per category:", df["category"].value_counts().to_dict())
    return len(df)
