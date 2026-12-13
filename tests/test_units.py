"""Unit tests for the parts that decide the results: decoding, page matching, identifiers,
protections, consent text matching and input validation.  Run:  python -m pytest -q
"""
import base64
import json
from pathlib import Path

import pytest

from t2i import extract as X
from t2i.config import ConfigError, load_config
from t2i.consent import GENERIC_TEXT
from t2i.domains import TrackerList, site_of
from t2i.infer import protected_text, tokenize
from t2i.trackers_fetch import build, parse_disconnect, parse_easyprivacy

PAGE = "https://www.example.ca/health/depression-treatment?utm=1"
TITLE = "Depression treatment | Example Clinic"


def entry(url, body=None, headers=(), cookies=()):
    req = {"url": url, "method": "POST" if body else "GET", "headers": [dict(name=n, value=v) for n, v in headers],
           "cookies": [dict(name=n, value=v) for n, v in cookies]}
    if body:
        req["postData"] = {"text": body}
    return {"request": req}


def received(e):
    return X.match_fields(X.request_fields(e), X.page_needles(PAGE, PAGE, [TITLE]))


# ---- domains ---------------------------------------------------------------------------
def test_site_of_handles_public_suffixes_and_unknown_tlds():
    assert site_of("https://www.shop.example.co.uk/x") == "example.co.uk"
    assert site_of("sub.hospital.on.ca") == "hospital.on.ca"
    assert site_of("http://clinic.test:8000/") == "clinic.test"       # demo hosts


# ---- decoding and page matching --------------------------------------------------------
def test_url_encoded_page_url_in_query_is_found():
    kinds = {r["kind"] for r in received(entry("https://t.example.com/c?dl=https%3A%2F%2Fwww.example.ca%2Fhealth%2Fdepression-treatment"))}
    assert kinds == {"url"}


def test_double_encoding_json_body_and_title_are_found():
    body = json.dumps({"ev": "PageView", "data": {"u": "https%3A%2F%2Fwww.example.ca%2Fhealth%2Fdepression-treatment",
                                                  "t": "Depression treatment | Example Clinic"}})
    kinds = {r["kind"] for r in received(entry("https://p.example.com/tr", body))}
    assert {"url", "title", "event"} <= kinds


def test_base64_wrapped_json_is_decoded():
    blob = base64.b64encode(json.dumps({"u": PAGE, "uid": "abc123def456"}).encode()).decode()
    assert any(r["kind"] == "url" for r in received(entry(f"https://e.example.com/e?d={blob}")))


def test_full_referer_counts_but_origin_only_referer_does_not():
    assert received(entry("https://x.example.com/p.gif", headers=[("Referer", PAGE)]))
    assert not received(entry("https://x.example.com/p.gif", headers=[("Referer", "https://www.example.ca/")]))


def test_request_without_page_data_reveals_nothing():
    assert received(entry("https://cdn.example.com/lib.js?v=3")) == []


def test_homepage_path_is_never_a_needle():
    assert X.page_needles("https://www.example.ca/", "https://www.example.ca/", ["Home"])["url"] == []


def test_search_term_is_matched_separately_from_url():
    n = X.page_needles("https://shop.example.ca/search?q=metformin+500", "", ["Search"])
    got = X.match_fields(X.request_fields(entry("https://t.example.com/c?term=metformin%20500")), n)
    assert [r["kind"] for r in got] == ["search"]


# ---- identifiers ------------------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [
    ("fb.1.1794853168323.9668682728", True), ("1234567.1700000000", True),
    ("1794853168323", False),            # bare timestamp
    ("PageView", False), ("en-CA", False), ("00000000", False),
    ("d41d8cd98f00b204e9800998ecf8427e", True),
])
def test_looks_like_id(value, expected):
    assert X.looks_like_id(value) is expected


def test_id_must_be_stored_or_sent_as_cookie():
    e = entry("https://t.example.com/c?cid=1234567.1700000000&tid=G-ABC1234567")
    fields = X.request_fields(e)
    assert X.candidate_ids(e, fields, stored=["GA1.1.1234567.1700000000"]) == ["1234567.1700000000"]   # part of a cookie
    assert X.candidate_ids(e, fields, stored=[]) == []                                                 # not stored anywhere
    third_party_cookie = entry("https://t.example.com/c", cookies=[("uid", "a81f3c2e9b7d4410")])
    assert X.candidate_ids(third_party_cookie, [], stored=[]) == ["a81f3c2e9b7d4410"]


# ---- protections ------------------------------------------------------------------------
REC = [{"kind": "url", "key": "dl", "value": PAGE}, {"kind": "title", "key": "dt", "value": TITLE},
       {"kind": "event", "key": "ev", "value": "ViewContent"}]


def test_protections_remove_what_they_claim():
    assert "depression" in protected_text(REC, "baseline")
    sp = protected_text(REC, "strip_paths")
    assert "www.example.ca" in sp and "/health" not in sp and "Depression treatment" in sp
    ste = protected_text(REC, "strip_titles_events")
    assert "depression-treatment" in ste and "Example Clinic" not in ste and "ViewContent" not in ste
    assert protected_text(REC, "domain_only") == "www.example.ca"


def test_tokenize_splits_slugs_and_folds_accents():
    assert tokenize("/sante-sexuelle/d%C3%A9pistage_its?x=1") == ["sante", "sexuelle", "depistage", "its"]


# ---- consent text matching --------------------------------------------------------------
@pytest.mark.parametrize("text", ["Accept all", "Accept All Cookies", "Tout accepter", "J'accepte", "OK", "I agree"])
def test_accept_texts(text):
    assert GENERIC_TEXT["accept"].match(text)


@pytest.mark.parametrize("text", ["Reject all", "Tout refuser", "Decline", "Necessary only", "Continuer sans accepter"])
def test_reject_texts(text):
    assert GENERIC_TEXT["reject"].match(text) and not GENERIC_TEXT["accept"].match(text)


@pytest.mark.parametrize("text", ["Accept and continue to checkout", "Cookie settings", "Learn more", "Manage preferences"])
def test_unrelated_buttons_are_not_clicked(text):
    assert not GENERIC_TEXT["accept"].match(text) and not GENERIC_TEXT["reject"].match(text)


# ---- tracker lists ----------------------------------------------------------------------
def test_tracker_list_parsers_and_lookup(tmp_path):
    disc = parse_disconnect({"categories": {
        "Advertising": [{"AdCo": {"https://adco.example/": ["adco.example", "adco-cdn.example"]}}],
        "Content": [{"CdnCo": {"https://cdnco.example/": ["cdnco.example"]}}]}})
    ep = parse_easyprivacy("! comment\n||spy.example^\n||brightdata.example^$third-party\n||x.example/path^\n@@||ok.example^")
    assert ep == {"spy.example", "brightdata.example"}
    data = build({"adco.example": {"displayName": "AdCo Inc"}}, disc, ep)
    f = tmp_path / "t.json"
    f.write_text(json.dumps(data))
    tl = TrackerList(f)
    assert tl.entity("px.adco.example") == "AdCo Inc" and tl.is_known_tracker("px.adco.example")
    assert not tl.is_known_tracker("cdnco.example")                    # Content category is not tracking
    assert tl.is_known_tracker("spy.example") and tl.entity("unknown.example.org") == "example.org"


# ---- input validation -------------------------------------------------------------------
def _project(tmp_path, pages_rows, sites_rows="s1,example.ca,commercial,ON"):
    (tmp_path / "config.yaml").write_text(
        "paths: {sites: sites.csv, pages: pages.csv, personas: p.yaml, training: t.csv, trackers: t.json, "
        "manual_audit: a.csv, outputs: out}\nbrowser: {}\ncrawl: {consent_states: [none], repeats: 1}\n"
        "inference: {threshold: 0.5, sensitive_categories: [mental_health]}\n")
    (tmp_path / "sites.csv").write_text("site_id,domain,group,province\n" + sites_rows + "\n")
    (tmp_path / "pages.csv").write_text("page_id,site_id,url,category\n" + pages_rows + "\n")
    return load_config(tmp_path / "config.yaml")


def test_bad_inputs_fail_with_clear_messages(tmp_path):
    with pytest.raises(ConfigError, match="category"):
        _project(tmp_path, "p1,s1,https://example.ca/a,not_a_category").pages()
    with pytest.raises(ConfigError, match="unknown site"):
        _project(tmp_path, "p1,nope,https://example.ca/a,control").pages()
    with pytest.raises(ConfigError, match="group"):
        _project(tmp_path, "p1,s1,https://example.ca/a,control", "s1,example.ca,government,ON").sites()
    cfg = _project(tmp_path, "# a comment row,,,\np1,s1,https://example.ca/a,mental_health")
    assert list(cfg.pages()) == ["p1"]


def test_shipped_templates_load():
    cfg = load_config(Path(__file__).resolve().parent.parent / "config.yaml")
    assert cfg.sites() and cfg.pages() and cfg.personas()


# ---- bot-wall detection -----------------------------------------------------------------
def test_block_pages_are_recognised_but_normal_pages_are_not():
    from t2i.crawl import BLOCK_TEXT
    assert BLOCK_TEXT.search("Please verify you are human to continue")
    assert BLOCK_TEXT.search("Access Denied - you don't have permission")
    assert not BLOCK_TEXT.search("Depression | City Hospital. This site is protected by reCAPTCHA.")


# ---------------------------------------------------------------- held-out / leakage (added Dec 9)
def test_grouped_cv_scores_only_real_rows():
    import pandas as pd
    from t2i.infer import InterestClassifier
    cats = ["mental_health", "debt"]
    rows = []
    for i, site in enumerate(["a.ca", "b.ca", "c.ca", "d.ca"]):
        rows += [{"text": f"/depression anxiety therapy {site}", "category": "mental_health", "site": site},
                 {"text": f"/consumer proposal bankruptcy {site}", "category": "debt", "site": site},
                 {"text": f"/parking careers {site}", "category": "control", "site": site}]
    rows += [{"text": "seed depression", "category": "mental_health", "site": "seed"}]
    df = pd.DataFrame(rows)
    rep = InterestClassifier(cats, 0.5).cross_validate(df, folds=4)
    assert rep["scored_on"].iloc[0].startswith("real pages")
    assert int(rep.loc[rep["category"] == "macro avg", "support"].iloc[0]) == 12   # seed row not scored


def test_heldout_report_has_any_sensitive_row():
    import pandas as pd
    from t2i.infer import InterestClassifier
    tr = pd.DataFrame({"text": ["depression anxiety"] * 3 + ["parking map"] * 3,
                       "category": ["mental_health"] * 3 + ["control"] * 3})
    clf = InterestClassifier(["mental_health"], 0.5).fit(tr)
    rep, pred, _ = clf.evaluate_heldout(["/depression clinic", "/parking"], ["mental_health", "control"])
    assert pred == ["mental_health", "control"]
    assert "any_sensitive_vs_control" in set(rep["category"])
