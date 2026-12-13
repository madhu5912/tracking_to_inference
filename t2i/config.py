"""Configuration and input-file loading.

Everything the pipeline reads from disk (config, sites, pages, personas) goes
through this module, so file-format problems surface in one place with a clear
message instead of deep inside a crawl.
"""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SITE_GROUPS = {"commercial", "hospital", "nonprofit"}
CONTROL = "control"


class ConfigError(Exception):
    """Raised when a config or input file is missing or malformed."""


@dataclass
class Site:
    site_id: str
    domain: str                 # registrable domain, e.g. example.ca
    group: str                  # commercial | hospital | nonprofit  (decides the legal benchmark)
    province: str               # ON, QC, ... (QC commercial sites are also assessed under Law 25)
    accept_selector: str = ""   # optional manual "consent recipe" (CSS selector) for this site
    reject_selector: str = ""
    first_party_domains: list[str] = field(default_factory=list)  # other domains the site itself owns
    notes: str = ""


@dataclass
class Page:
    page_id: str
    site_id: str
    url: str
    category: str               # agreed label: a sensitive category or "control"
    label_a: str = ""           # annotator A's independent label (for Cohen's kappa)
    label_b: str = ""           # annotator B's independent label


@dataclass
class Config:
    root: Path                  # folder containing the config file; relative paths resolve against it
    raw: dict

    # ---- convenient accessors -------------------------------------------------
    def path(self, key: str) -> Path:
        p = Path(self.raw["paths"][key])
        return p if p.is_absolute() else self.root / p

    @property
    def out(self) -> Path:
        return self.path("outputs")

    @property
    def crawl(self) -> dict:
        return self.raw["crawl"]

    @property
    def browser(self) -> dict:
        return self.raw["browser"]

    @property
    def chrome_path(self) -> str | None:
        """Browser binary: T2I_CHROME environment variable, else config, else Playwright's Chromium."""
        return os.environ.get("T2I_CHROME") or self.browser.get("executable_path") or None

    @property
    def categories(self) -> list[str]:
        return list(self.raw["inference"]["sensitive_categories"])

    @property
    def threshold(self) -> float:
        return float(self.raw["inference"]["threshold"])

    # ---- input files ------------------------------------------------------------
    def sites(self) -> dict[str, Site]:
        rows = _read_csv(self.path("sites"), ["site_id", "domain", "group", "province"])
        out: dict[str, Site] = {}
        for r in rows:
            if r["group"] not in SITE_GROUPS:
                raise ConfigError(f"sites.csv: site {r['site_id']!r} has group {r['group']!r}; "
                                  f"use one of {sorted(SITE_GROUPS)}")
            if r["site_id"] in out:
                raise ConfigError(f"sites.csv: duplicate site_id {r['site_id']!r}")
            fp = [d.strip().lower() for d in r.get("first_party_domains", "").split(";") if d.strip()]
            out[r["site_id"]] = Site(r["site_id"], r["domain"].lower(), r["group"], r["province"].upper(),
                                     r.get("accept_selector", ""), r.get("reject_selector", ""), fp,
                                     r.get("notes", ""))
        return out

    def pages(self) -> dict[str, Page]:
        rows = _read_csv(self.path("pages"), ["page_id", "site_id", "url", "category"])
        valid = set(self.categories) | {CONTROL}
        sites = self.sites()
        out: dict[str, Page] = {}
        for r in rows:
            if r["category"] not in valid:
                raise ConfigError(f"pages.csv: page {r['page_id']!r} has category {r['category']!r}; "
                                  f"use one of {sorted(valid)}")
            if r["site_id"] not in sites:
                raise ConfigError(f"pages.csv: page {r['page_id']!r} refers to unknown site {r['site_id']!r}")
            if not r["url"].startswith(("http://", "https://")):
                raise ConfigError(f"pages.csv: page {r['page_id']!r} url must start with http:// or https://")
            if r["page_id"] in out:
                raise ConfigError(f"pages.csv: duplicate page_id {r['page_id']!r}")
            out[r["page_id"]] = Page(r["page_id"], r["site_id"], r["url"], r["category"],
                                     r.get("label_a", ""), r.get("label_b", ""))
        return out

    def personas(self) -> dict[str, list[str]]:
        """Return {persona_id: [page_id, ...]} in visiting order."""
        p = self.path("personas")
        if not p.exists():
            raise ConfigError(f"personas file not found: {p}")
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        pages = self.pages()
        out = {}
        for pid, spec in (data.get("personas") or {}).items():
            ids = list(spec.get("pages") or [])
            missing = [i for i in ids if i not in pages]
            if missing:
                raise ConfigError(f"personas.yaml: persona {pid!r} lists unknown page ids {missing}")
            out[str(pid)] = ids
        if not out:
            raise ConfigError("personas.yaml defines no personas")
        return out

    def persona_truth(self) -> dict[str, set[str]]:
        """Ground truth: the sensitive categories each persona's journey contains."""
        pages = self.pages()
        return {pid: {pages[i].category for i in ids} - {CONTROL} for pid, ids in self.personas().items()}


def load_config(path: str | Path = "config.yaml") -> Config:
    path = Path(path).resolve()
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    for section in ("paths", "browser", "crawl", "inference"):
        if section not in raw:
            raise ConfigError(f"{path.name}: missing section {section!r}")
    return Config(root=path.parent, raw=raw)


def _read_csv(path: Path, required: list[str]) -> list[dict]:
    if not path.exists():
        raise ConfigError(f"input file not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as f:   # utf-8-sig tolerates Excel's BOM
        reader = csv.DictReader(f)
        missing = [c for c in required if c not in (reader.fieldnames or [])]
        if missing:
            raise ConfigError(f"{path.name}: missing column(s) {missing}; found {reader.fieldnames}")
        rows = [{k: (v or "").strip() for k, v in r.items() if k} for r in reader]
    # Skip blank lines and comment rows (first cell starting with #).
    return [r for r in rows if r[required[0]] and not r[required[0]].startswith("#")]
