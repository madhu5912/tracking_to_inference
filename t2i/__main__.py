"""Command-line entry point:  python -m t2i <command> [options]

Typical order:  preflight -> crawl -> journeys -> extract -> train -> infer -> analyze
                -> validate -> release           (or `all` to run extract..analyze in one go)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

from . import analyze as A
from . import extract as X
from . import infer as I
from . import tools as T
from .config import Config, ConfigError, load_config


def _requests(cfg: Config) -> pd.DataFrame:
    f = cfg.out / "processed" / "requests.csv"
    if not f.exists():
        sys.exit("No processed data yet. Run:  python -m t2i extract")
    return X.load(f)


def cmd_preflight(cfg, a):
    from . import preflight
    ok = preflight.run(cfg, launch_browser=not a.no_browser, check_network=not a.offline)
    sys.exit(0 if ok else 1)


def cmd_fetch_trackers(cfg, a):
    from .trackers_fetch import fetch
    meta = fetch(cfg.path("trackers"), Path(a.easyprivacy) if a.easyprivacy else None)
    print(f"  wrote {cfg.path('trackers')}: {meta}")


def _crawl(cfg, a, journeys: bool):
    from playwright.sync_api import sync_playwright
    from .crawl import Crawler, log_run
    run = log_run(cfg, "journeys" if journeys else "crawl")
    print(f"  exit IP: {run['exit_ip']}")
    with sync_playwright() as pw:
        c = Crawler(cfg, pw)
        try:
            n = c.crawl_journeys(a.retry_errors) if journeys else c.crawl_pages(a.limit, a.retry_errors, a.site)
        finally:
            c.close()
    print(f"  {n} new {'journeys' if journeys else 'visits'} recorded under {cfg.out / 'raw'}")


def cmd_crawl(cfg, a):
    _crawl(cfg, a, journeys=False)


def cmd_journeys(cfg, a):
    _crawl(cfg, a, journeys=True)


def cmd_extract(cfg, a):
    df = X.extract_all(cfg)
    if df.empty:
        sys.exit("No third-party requests found. Has the crawl run?")
    proc = cfg.out / "processed"
    X.save(df, proc / "requests.csv")
    visits = X.visits_table(cfg)
    visits.to_csv(proc / "visits.csv", index=False)
    X.fingerprinting(cfg).to_csv(proc / "fingerprinting.csv", index=False)
    print(f"  {len(df)} third-party requests from {df['visit_id'].nunique()} captures -> {proc / 'requests.csv'}")
    print("  tiers:", df["tier"].value_counts().to_dict())
    bad = visits[visits["status"] != "ok"]["status"].value_counts().to_dict()
    if bad:
        print(f"  page loads not usable: {bad}  (see processed/visits.csv)")


def _classifier(cfg):
    train = I.load_training(cfg)
    return I.InterestClassifier(cfg.categories, cfg.threshold).fit(train), train


def cmd_train(cfg, a):
    clf, train = _classifier(cfg)
    res = cfg.out / "results"
    res.mkdir(parents=True, exist_ok=True)
    n_real = int((train["site"] != "seed").sum())
    print(f"  training rows: {len(train)} ({n_real} real pages from {train.loc[train.site != 'seed', 'site'].nunique()}"
          f" sites outside the sample, {len(train) - n_real} seed texts)")
    cv = clf.cross_validate(train)
    cv.to_csv(res / "classifier_cv.csv", index=False)
    print("  [1] cross-validation on the training set:")
    print(cv.round(3).to_string(index=False))
    held = I.heldout_pages(cfg)
    if len(held):
        rep, pred, top = clf.evaluate_heldout(held["text"].tolist(), held["category"].tolist())
        held["predicted"], held["top_probability"] = pred, top
        held["correct"] = held["predicted"] == held["category"]
        rep.to_csv(res / "classifier_heldout.csv", index=False)
        held.to_csv(res / "classifier_heldout_pages.csv", index=False)
        print(f"  [2] HELD-OUT test on {len(held)} labelled crawl pages the model never saw "
              f"(accuracy {held['correct'].mean():.1%}):")
        print(rep.round(3).to_string(index=False))
        wrong = held[~held["correct"]]
        if len(wrong):
            print(f"  {len(wrong)} misclassified page(s) -> {res / 'classifier_heldout_pages.csv'}")
    else:
        print("  [2] held-out test skipped: no crawled pages yet")
    print(f"  threshold fixed at {cfg.threshold} (never tuned on the held-out pages)")


def cmd_infer(cfg, a):
    clf, _ = _classifier(cfg)
    inf = I.run_inference(cfg, _requests(cfg), clf)
    res = cfg.out / "results"
    res.mkdir(parents=True, exist_ok=True)
    inf.to_csv(res / "inference_by_tracker.csv", index=False)
    summ = I.summarize(cfg, inf)
    summ.to_csv(res / "inference_summary.csv", index=False)
    print(summ[summ["protection"] == "baseline"].to_string(index=False))


def cmd_analyze(cfg, a):
    req, res = _requests(cfg), cfg.out / "results"
    res.mkdir(parents=True, exist_ok=True)
    visits = pd.read_csv(cfg.out / "processed" / "visits.csv", keep_default_na=False)
    pst = A.page_state_table(cfg, req, visits)
    pst.to_csv(res / "page_by_state.csv", index=False)
    scores = A.site_scores(cfg, req, visits)
    scores.to_csv(res / "site_scores.csv", index=False)
    graph = A.exposure_graph(req)
    graph.to_csv(res / "exposure_graph.csv", index=False)
    A.stability(req).to_csv(res / "stability.csv", index=False)
    f = res / "inference_summary.csv"
    summ = pd.read_csv(f) if f.exists() else pd.DataFrame()
    (res / "summary.md").write_text(A.hypotheses(cfg, pst, summ), encoding="utf-8")
    figs = A.figures(cfg, pst, A.recipients(req), summ, res / "figures")
    print(f"  tables, summary.md and {len(figs)} figure(s) -> {res}")
    cols = ["site_id", "group", "banner", "pre_choice_worst_tier", "after_reject_worst_tier",
            "predictability", "manageability", "disassociability"]
    print(scores[scores["crawled"]][cols].to_string(index=False))


def cmd_validate(cfg, a):
    k = T.label_agreement(cfg)
    print(f"  label agreement: {k}")
    if cfg.path("manual_audit").exists():
        metrics, wrong = T.validate_against_audit(cfg, _requests(cfg))
        res = cfg.out / "results"
        res.mkdir(parents=True, exist_ok=True)
        metrics.to_csv(res / "validation_extractor.csv", index=False)
        wrong.to_csv(res / "validation_disagreements.csv", index=False)
        print(metrics.to_string(index=False))
        if len(wrong):
            print(f"  {len(wrong)} disagreement(s) -> {res / 'validation_disagreements.csv'}")
    else:
        print(f"  no manual audit file at {cfg.path('manual_audit')}; see data/manual_audit_template.csv")


def cmd_release(cfg, a):
    print(f"  wrote {T.release(cfg, _requests(cfg))}  (identifiers hashed; raw captures not included)")


def cmd_cname(cfg, a):
    df = T.cname_check(cfg)
    df.to_csv(cfg.out / "processed" / "cname_cloaking.csv", index=False)
    print(df.to_string(index=False) if len(df) else "  no cross-site CNAME aliases found")


def cmd_build_training(cfg, a):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        n = T.build_training(cfg, Path(a.urls), Path(a.out), pw)
    print(f"  wrote {n} training texts to {a.out}; review them. Do NOT merge them by hand:")
    print(f"  `train` reads them automatically (paths.training_real) next to the seed texts in {cfg.path('training')}")


def cmd_all(cfg, a):
    for step in (cmd_extract, cmd_train, cmd_infer, cmd_analyze, cmd_validate):
        print(f"\n== {step.__name__[4:]} ==")
        step(cfg, a)


def cmd_demo(cfg_unused, a):
    """Run the whole pipeline against the local test web (no internet needed)."""
    import shutil
    import threading
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from testweb import server
    cfg = load_config(Path(__file__).resolve().parent.parent / "testweb" / "config_demo.yaml")
    if cfg.out.exists() and not a.keep:
        shutil.rmtree(cfg.out)
    srv = server.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ns = argparse.Namespace(limit=None, retry_errors=False, site=None)
        print("== crawl (test web) ==");   cmd_crawl(cfg, ns)
        print("== journeys ==");           cmd_journeys(cfg, ns)
    finally:
        srv.shutdown()
    cmd_all(cfg, a)
    print("\n== release ==");              cmd_release(cfg, a)
    print(f"\nDemo finished. Open {cfg.out / 'results' / 'summary.md'} and the figures folder beside it.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m t2i", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="config.yaml", help="path to the YAML config (default: config.yaml)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("preflight", help="pre-run checklist")
    s.add_argument("--no-browser", action="store_true", help="skip the browser launch test")
    s.add_argument("--offline", action="store_true", help="skip the exit-IP check")
    s = sub.add_parser("fetch-trackers", help="download and build the tracker/entity list")
    s.add_argument("--easyprivacy", help="path to a locally downloaded easyprivacy.txt")
    for name, helptext in (("crawl", "visit every page in three consent states"),
                           ("journeys", "run the persona journeys")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("--retry-errors", action="store_true", help="redo visits that ended in an error")
        if name == "crawl":
            s.add_argument("--limit", type=int, help="stop after N new visits (the next run resumes)")
            s.add_argument("--site", help="only this site_id (useful when writing a consent recipe)")
    sub.add_parser("extract", help="raw captures -> request table with tiers")
    sub.add_parser("train", help="train the classifier and report held-out accuracy")
    sub.add_parser("infer", help="inference attack and what-if protections")
    sub.add_parser("analyze", help="tables, framework scores, summary and figures")
    sub.add_parser("validate", help="label agreement and comparison with the manual audit")
    sub.add_parser("release", help="shareable data set with hashed identifiers")
    sub.add_parser("cname", help="(stretch) detect CNAME-cloaked trackers; needs DNS")
    s = sub.add_parser("build-training", help="collect training text from labelled URLs")
    s.add_argument("--urls", default="data/training_urls.csv")
    s.add_argument("--out", default="data/training_collected.csv")
    sub.add_parser("all", help="extract + train + infer + analyze + validate")
    s = sub.add_parser("demo", help="end-to-end run on the local test web")
    s.add_argument("--keep", action="store_true", help="keep previous demo output and resume")

    a = p.parse_args(argv)
    try:
        cfg = None if a.command == "demo" else load_config(a.config)
        globals()["cmd_" + a.command.replace("-", "_")](cfg, a)
    except ConfigError as e:
        sys.exit(f"Configuration problem: {e}")


if __name__ == "__main__":
    main()
