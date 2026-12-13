"""Inference attack and what-if protections.

The classifier is deliberately simple and transparent (TF-IDF + logistic regression). It is
trained on data/training_pages.csv, which must never contain the pages used in journeys;
otherwise the result would be circular. The decision threshold is fixed in config.yaml
before any results are seen.

Linking assumption: everything one company receives during a
journey is treated as one profile. A shared identifier makes that link certain; without
one the company would need the IP address or a fingerprint. The output therefore also
reports how many sites each company could link through an identical identifier.
"""
from __future__ import annotations

import json
import re
from urllib.parse import unquote_plus, urlsplit

import numpy as np
import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report
from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold, cross_val_predict
from sklearn.pipeline import FeatureUnion, Pipeline

from .config import CONTROL, Config

PROTECTIONS = ["baseline", "honour_reject", "strip_paths", "strip_titles_events", "domain_only"]
SCOPES = ["all", "post_choice"]
# Tokens that appear in almost every URL and say nothing about the topic.
STOP = {"http", "https", "www", "com", "org", "net", "html", "htm", "php", "aspx", "index", "page", "pages",
        "the", "and", "for", "les", "des", "pour", "test"}


def tokenize(text: str) -> list[str]:
    """Lower-case, strip accents-insensitively, split URLs and titles into letter-only words."""
    text = unquote_plus(str(text)).lower()
    text = text.translate(str.maketrans("àâäçéèêëîïôöùûüÿ", "aaaceeeeiioouuuy"))
    return [t for t in re.findall(r"[a-z]{3,}", text) if t not in STOP]


def _joined(text: str) -> str:
    return " ".join(tokenize(text))


class InterestClassifier:
    """Multinomial logistic regression over the sensitive categories plus an explicit "control" class.

    Features: word 1-2-grams and character 3-5-grams (the latter cope with URL slugs, plurals and
    French/English variants such as diabete/diabetes). A text gets a sensitive category only when
    that category is the most likely class AND its probability reaches the fixed threshold.
    This design was chosen by cross-validation on the training set only, never on crawl results.
    """

    def __init__(self, categories: list[str], threshold: float):
        self.categories, self.threshold = categories, threshold
        feats = FeatureUnion([
            ("words", TfidfVectorizer(tokenizer=tokenize, token_pattern=None, lowercase=False,
                                      ngram_range=(1, 2), sublinear_tf=True)),
            ("chars", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True,
                                      preprocessor=_joined)),
        ])
        self.model = Pipeline([("features", feats), ("clf", LogisticRegression(C=10.0, max_iter=3000))])

    def fit(self, train: pd.DataFrame):
        self.model.fit(train["text"].tolist(), train["category"].tolist())
        return self

    def _decide(self, proba: np.ndarray, classes) -> list[str]:
        top = proba.argmax(axis=1)
        return [str(classes[i]) if proba[n, i] >= self.threshold else CONTROL for n, i in enumerate(top)]

    def cross_validate(self, train: pd.DataFrame, folds: int = 5) -> pd.DataFrame:
        """Held-out accuracy of the classifier on its own training set (validation section).

        When real pages are present (a "site" column), folds are grouped by website: every page of a
        site is in the same fold, so a score never comes from a site the model has already seen.
        Hand-written seed rows are always trained on but never scored, because they are not real pages.
        """
        y = np.asarray(train["category"].tolist())
        texts = train["text"].tolist()
        n_min = int(train["category"].value_counts().min())
        k = max(2, min(folds, n_min))
        site = train["site"].astype(str).tolist() if "site" in train else ["seed"] * len(train)
        real = np.array([s not in ("", "seed") for s in site])
        if real.any():
            groups = [s if r else f"seed_{i}" for i, (s, r) in enumerate(zip(site, real))]
            k = max(2, min(k, len({g for g, r in zip(groups, real) if r})))
            cv = StratifiedGroupKFold(n_splits=k, shuffle=True, random_state=0)
            proba = cross_val_predict(self.model, texts, y, cv=cv, groups=groups, method="predict_proba")
        else:
            cv = StratifiedKFold(n_splits=k, shuffle=True, random_state=0)
            proba = cross_val_predict(self.model, texts, y, cv=cv, method="predict_proba")
            real[:] = True
        pred = np.asarray(self._decide(proba, sorted(set(y))))
        rep = classification_report(y[real], pred[real], labels=self.categories + [CONTROL],
                                    output_dict=True, zero_division=0)
        out = pd.DataFrame(rep).T.reset_index(names="category")
        has_real = "site" in train and (train["site"].astype(str) != "seed").any()
        out["scored_on"] = "real pages, folds grouped by site" if has_real else "seed texts (random folds)"
        return out

    def evaluate_heldout(self, texts: list[str], truth: list[str]) -> tuple[pd.DataFrame, list[str], list[float]]:
        """Score the trained model on pages it never saw (the labelled crawl pages)."""
        X = self.model.named_steps["features"].transform(texts)
        clf = self.model.named_steps["clf"]
        proba = clf.predict_proba(X)
        pred = self._decide(proba, list(clf.classes_))
        known = np.asarray(X.sum(axis=1)).ravel() > 0
        pred = [p if k else CONTROL for p, k in zip(pred, known)]
        top = proba.max(axis=1).round(3).tolist()
        rep = classification_report(truth, pred, labels=self.categories + [CONTROL], output_dict=True,
                                    zero_division=0)
        df = pd.DataFrame(rep).T.reset_index(names="category")
        sens_t = [t != CONTROL for t in truth]
        sens_p = [p != CONTROL for p in pred]
        tp = sum(a and b for a, b in zip(sens_t, sens_p))
        extra = pd.DataFrame([{
            "category": "any_sensitive_vs_control",
            "precision": tp / max(1, sum(sens_p)), "recall": tp / max(1, sum(sens_t)),
            "f1-score": 2 * tp / max(1, sum(sens_p) + sum(sens_t)), "support": sum(sens_t)}])
        return pd.concat([df, extra], ignore_index=True), pred, top

    def predict(self, texts: list[str]) -> list[set[str]]:
        """One set per text: empty, or the single sensitive category assigned to it."""
        if not texts:
            return []
        X = self.model.named_steps["features"].transform(texts)
        clf = self.model.named_steps["clf"]
        labels = self._decide(clf.predict_proba(X), list(clf.classes_))
        known = np.asarray(X.sum(axis=1)).ravel() > 0     # nothing recognisable -> no prediction, never a guess
        return [{lab} if k and lab != CONTROL else set() for lab, k in zip(labels, known)]


def load_training(cfg: Config) -> pd.DataFrame:
    """Seed texts (paths.training) plus, if present, real pages collected by build-training
    (paths.training_real). Real rows from a site in the crawl sample are refused (leakage)."""
    train = pd.read_csv(cfg.path("training"), comment="#", keep_default_na=False)
    train["site"] = "seed"
    real_key = cfg.raw["paths"].get("training_real")
    if real_key:
        real_path = cfg.path("training_real")
        if real_path.exists():
            real = pd.read_csv(real_path, comment="#", keep_default_na=False)
            from .domains import site_of
            blocked = set()
            for s in cfg.sites().values():
                blocked |= {site_of(s.domain), *map(site_of, s.first_party_domains)}
            leak = real[real["site"].isin(blocked)]
            if len(leak):
                raise ValueError(f"{len(leak)} real training row(s) come from crawl-sample sites: "
                                 f"{leak['source'].head(3).tolist()}")
            if not cfg.raw["inference"].get("use_seed_training", True):
                train = train.iloc[0:0]
            train = pd.concat([train, real[["text", "category", "site"]]], ignore_index=True)
    bad = set(train["category"]) - set(cfg.categories) - {CONTROL}
    if bad:
        raise ValueError(f"training file has unknown categories: {sorted(bad)}")
    return train


def heldout_pages(cfg: Config) -> pd.DataFrame:
    """One row per labelled crawl page: the text a tracker sees (URL path + query + page title)
    taken from the first successful no-interaction visit, and the agreed human category."""
    pages = cfg.pages()
    rows = []
    for pid, p in pages.items():
        cands = sorted((cfg.out / "raw" / "pages").glob(f"{pid}__none__r*/visit.json"))
        for f in cands:
            try:
                step = json.loads(f.read_text())["steps"][0]
            except Exception:
                continue
            if step.get("status") != "ok" or int(step.get("http_status") or 0) >= 400:
                continue
            u = urlsplit(step.get("final_url") or step["url"])
            title = step.get("title_before_choice") or step.get("title") or ""
            rows.append({"page_id": pid, "site_id": p.site_id, "category": p.category,
                         "text": f"{unquote_plus(u.path)} {unquote_plus(u.query)} {title}".strip()})
            break
    return pd.DataFrame(rows, columns=["page_id", "site_id", "category", "text"])


# ------------------------------------------------------------- protections
def _origin(value: str) -> str:
    p = urlsplit(value if "://" in value else "//" + value.lstrip("/"))
    return p.hostname or ""


def protected_text(received: list[dict], protection: str) -> str:
    """The text a tracker would hold about one request if a protection had been in place."""
    parts = []
    for item in received:
        kind, value = item["kind"], item["value"]
        if protection == "strip_paths" and kind == "url":
            value = _origin(value) if "://" in value else ""        # keep only the site, drop path and query
        elif protection == "strip_titles_events" and kind != "url":
            continue                                                # drop titles, search terms, event details
        elif protection == "domain_only":
            if kind != "url" or "://" not in value:
                continue
            value = _origin(value)
        parts.append(value)
    return " ".join(p for p in parts if p)


def run_inference(cfg: Config, requests: pd.DataFrame, clf: InterestClassifier) -> pd.DataFrame:
    """One row per persona x consent state x scope x protection x company."""
    truth = cfg.persona_truth()
    j = requests[(requests["kind"] == "journey") & requests["tier"].isin(["T2", "T3"])]
    rows = []
    for (persona, state), grp in j.groupby(["persona", "state"]):
        for scope in SCOPES:
            # "all" = everything sent during the journey; "post_choice" = only what was sent
            # after the visitor clicked Accept/Reject (for state "none" the two are the same).
            g_scope = grp if scope == "all" or state == "none" else grp[grp["phase"] == "post"]
            for protection in PROTECTIONS:
                g = g_scope
                if protection == "honour_reject" and state == "reject":
                    g = g[g["phase"] != "post"]                     # as if Reject had really stopped tracking
                prot = "baseline" if protection == "honour_reject" else protection
                for entity, ge in g.groupby("entity"):
                    texts = sorted({t for t in (protected_text(r, prot) for r in ge["received"]) if t})
                    predicted = set().union(*clf.predict(texts)) if texts else set()
                    ids = [v for ids_ in ge["ids"] for v in ids_]
                    by_id = ge[ge["has_id"]].explode("ids").groupby("ids")["site_id"].nunique()
                    t = truth.get(persona, set())
                    rows.append({
                        "persona": persona, "state": state, "scope": scope, "protection": protection,
                        "entity": entity, "n_requests": len(ge), "n_sites": ge["site_id"].nunique(),
                        "max_sites_linked_by_one_id": int(by_id.max()) if len(by_id) else 0,
                        "has_id": bool(ids), "truth": json.dumps(sorted(t)), "predicted": json.dumps(sorted(predicted)),
                        "tp": len(predicted & t), "fp": len(predicted - t), "fn": len(t - predicted),
                    })
    return pd.DataFrame(rows)


def summarize(cfg: Config, inf: pd.DataFrame) -> pd.DataFrame:
    """Headline numbers per consent state, scope and protection."""
    truth = cfg.persona_truth()
    out = []
    for state in cfg.crawl["consent_states"]:
        for scope in SCOPES:
            for protection in PROTECTIONS:
                g = inf[(inf["state"] == state) & (inf["scope"] == scope) & (inf["protection"] == protection)]
                tp, fp = g["tp"].sum() if len(g) else 0, g["fp"].sum() if len(g) else 0
                # "Any-tracker recall": share of each persona's true interests that at least one company inferred.
                found = total = 0
                for persona, t in truth.items():
                    got = set().union(*[set(json.loads(p)) for p in g[g["persona"] == persona]["predicted"]] or [set()])
                    found, total = found + len(got & t), total + len(t)
                out.append({
                    "state": state, "scope": scope, "protection": protection,
                    "precision": round(tp / (tp + fp), 3) if tp + fp else None,
                    "any_tracker_recall": round(found / total, 3) if total else None,
                    "inference_reach": int(g[g["tp"] > 0]["entity"].nunique()) if len(g) else 0,
                    "false_positive_predictions": int(fp),
                })
    return pd.DataFrame(out)
