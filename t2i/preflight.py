"""Pre-run checklist. Run `python -m t2i preflight` before every crawl session.

Each check prints PASS, WARN or FAIL. A FAIL means the crawl would break or produce
unusable data.
"""
from __future__ import annotations

import importlib
import shutil
import sys
from collections import Counter

from .config import CONTROL, Config, ConfigError
from .domains import TrackerList, site_of

REQUIRED = ["playwright", "pandas", "numpy", "sklearn", "scipy", "matplotlib", "yaml", "tldextract", "dns"]


def run(cfg: Config, launch_browser: bool = True, check_network: bool = True) -> bool:
    results: list[tuple[str, str, str]] = []
    add = lambda level, name, detail="": results.append((level, name, detail))

    # 1. Python and packages
    v = sys.version_info
    add("PASS" if v >= (3, 11) else "FAIL", "Python 3.11 or newer", f"found {v.major}.{v.minor}.{v.micro}")
    missing = [m for m in REQUIRED if importlib.util.find_spec(m) is None]
    add("FAIL" if missing else "PASS", "Required packages installed",
        f"missing: {missing} -> pip install -r requirements.txt" if missing else "")

    # 2. Input files
    sites = pages = None
    try:
        sites, pages = cfg.sites(), cfg.pages()
        add("PASS", "sites.csv and pages.csv load", f"{len(sites)} sites, {len(pages)} pages")
    except ConfigError as e:
        add("FAIL", "sites.csv and pages.csv load", str(e))
    if sites and pages:
        examples = [s.site_id for s in sites.values() if "example" in s.domain]
        add("FAIL" if examples else "PASS", "Template example rows replaced with real sites",
            f"still present: {examples}" if examples else "")
        by_site = Counter(p.site_id for p in pages.values())
        no_pages = [s for s in sites if s not in by_site]
        add("WARN" if no_pages else "PASS", "Every site has at least one page", f"no pages: {no_pages}" if no_pages else "")
        no_control = [s for s in sites if s in by_site
                      and not any(p.category == CONTROL for p in pages.values() if p.site_id == s)]
        add("WARN" if no_control else "PASS", "Every site has a control page",
            f"no control page: {no_control}" if no_control else "")
        mismatch = [p.page_id for p in pages.values()
                    if site_of(p.url) not in {site_of(sites[p.site_id].domain),
                                              *map(site_of, sites[p.site_id].first_party_domains)}]
        add("FAIL" if mismatch else "PASS", "Page URLs belong to their site's domain",
            f"check: {mismatch[:5]}" if mismatch else "")
        home = [p.page_id for p in pages.values() if p.category != CONTROL
                and len(p.url.split("://", 1)[-1].partition("/")[2].strip("/")) < 3]
        add("WARN" if home else "PASS", "Sensitive pages are not bare homepages",
            f"a homepage URL cannot reveal a topic: {home}" if home else "")
        unlabelled = sum(1 for p in pages.values() if not (p.label_a and p.label_b))
        add("WARN" if unlabelled else "PASS", "Both annotators labelled every page (for Cohen's kappa)",
            f"{unlabelled} page(s) missing label_a/label_b" if unlabelled else "")
        cats = Counter(p.category for p in pages.values())
        thin = [c for c in cfg.categories if cats[c] < 3]
        add("WARN" if thin else "PASS", "At least 3 pages per sensitive category", f"thin: {thin}" if thin else "")
        if int(cfg.crawl["repeats"]) < 2:
            add("WARN", "repeats >= 2", "with one repeat, site-wide IDs cannot be told apart from visitor IDs")
        try:
            personas, truth = cfg.personas(), cfg.persona_truth()
            empty = [p for p, t in truth.items() if not t]
            add("PASS", "personas.yaml loads", f"{len(personas)} personas")
            add("PASS" if empty else "WARN", "A control persona exists (visits no sensitive page)",
                "" if empty else "add one: it measures false positives")
        except ConfigError as e:
            add("FAIL", "personas.yaml loads", str(e))

    # 3. Classifier training data
    try:
        from .infer import load_training
        train = load_training(cfg)
        counts = train["category"].value_counts()
        need = int(cfg.raw["inference"].get("min_train_per_category", 15))
        low = [c for c in cfg.categories + [CONTROL] if counts.get(c, 0) < need]
        add("FAIL" if any(counts.get(c, 0) == 0 for c in cfg.categories) else "WARN" if low else "PASS",
            f"Training set has >= {need} texts per category", f"low: {low}" if low else f"{len(train)} texts")
        if pages:
            tokens = lambda u: u.split("://", 1)[-1].lower()
            leak = [p.page_id for p in pages.values() if any(tokens(p.url) in str(t).lower() for t in train.get("source", []))]
            add("FAIL" if leak else "PASS", "No crawl page appears in the training set (no circularity)",
                f"remove from training: {leak}" if leak else "")
    except Exception as e:
        add("FAIL", "Training set loads", str(e))

    # 4. Tracker list
    tl = TrackerList(cfg.path("trackers"))
    n = len(tl.map)
    add("PASS" if n > 1000 else "WARN" if n else "FAIL", "Tracker/entity list present",
        f"{n} domains, built {tl.meta.get('built', '?')}" if n else "run: python -m t2i fetch-trackers")

    # 5. Output folder and disk
    try:
        cfg.out.mkdir(parents=True, exist_ok=True)
        free_gb = shutil.disk_usage(cfg.out).free / 1e9
        add("PASS" if free_gb > 5 else "WARN", "Output folder writable, disk space", f"{free_gb:.1f} GB free")
    except OSError as e:
        add("FAIL", "Output folder writable", str(e))

    # 6. Browser
    if launch_browser:
        try:
            from playwright.sync_api import sync_playwright
            b = cfg.browser
            with sync_playwright() as pw:
                br = pw.chromium.launch(headless=True, executable_path=cfg.chrome_path)
                ver = br.version
                br.close()
            add("PASS", "Chromium launches", f"version {ver}")
        except Exception as e:
            add("FAIL", "Chromium launches", f"{str(e).splitlines()[0][:120]} -> python -m playwright install chromium")
    if not cfg.browser.get("headless", False):
        add("PASS", "Visible (non-headless) browser selected")
    else:
        add("WARN", "Visible (non-headless) browser selected", "headless browsers are blocked by more sites")

    # 7. Network position
    vpn = cfg.raw.get("vpn") or {}
    if check_network and vpn.get("ip_check_url"):
        from .crawl import exit_ip
        ip = exit_ip(cfg)
        if ip.get("error"):
            add("WARN", "Exit IP check", f"could not check: {ip['error'][:80]}")
        else:
            ok = ip.get("country") == vpn.get("expected_country")
            add("PASS" if ok else "WARN", f"Exit IP is in {vpn.get('expected_country')}",
                f"{ip.get('ip')} {ip.get('city')}, {ip.get('region')}, {ip.get('country')}")

    width = max(len(n) for _, n, _ in results)
    for level, name, detail in results:
        print(f"  [{level}] {name:<{width}}  {detail}")
    fails = sum(l == "FAIL" for l, _, _ in results)
    warns = sum(l == "WARN" for l, _, _ in results)
    print(f"\n  {len(results) - fails - warns} passed, {warns} warning(s), {fails} failure(s)")
    return fails == 0
