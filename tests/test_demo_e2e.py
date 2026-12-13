"""End-to-end check against the local test web.

Run `python -m t2i demo` first; these tests then read outputs_demo/. They are skipped
when the demo has not been run.
"""
import json
from pathlib import Path

import pandas as pd
import pytest

from t2i import extract as X
from t2i.analyze import state_view

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "outputs_demo"
pytestmark = pytest.mark.skipif(not (OUT / "processed" / "requests.csv").exists(),
                                reason="run `python -m t2i demo` first")


@pytest.fixture(scope="module")
def req():
    return X.load(OUT / "processed" / "requests.csv")


@pytest.fixture(scope="module")
def sv(req):
    return state_view(req)


def tiers(sv, page, state, tracker):
    """Set of tiers seen for one tracker on one page in one consent state (across repeats)."""
    g = sv[(sv.page_id == page) & (sv.state == state) & (sv.req_site == tracker)]
    return set(g.tier)


def test_consent_mode_tracker_sends_page_without_id_until_accept(sv):
    assert tiers(sv, "clinic_depression", "none", "analytics.test") == {"T2"}
    assert tiers(sv, "clinic_depression", "reject", "analytics.test") == {"T2"}     # still sent after Reject
    assert tiers(sv, "clinic_depression", "accept", "analytics.test") == {"T3"}


def test_pixel_sent_by_post_beacon_is_captured_and_stops_after_reject(sv):
    assert tiers(sv, "clinic_depression", "none", "adpixel.test") == {"T3"}         # POST body + stored ID
    assert tiers(sv, "clinic_depression", "reject", "adpixel.test") == set()
    assert tiers(sv, "clinic_depression", "accept", "adpixel.test") == {"T3"}


def test_compliant_site_sends_nothing_until_accept(sv):
    for page in ("pharmacy_search", "pharmacy_its"):
        assert not sv[(sv.page_id == page) & (sv.state.isin(["none", "reject"]))].page_revealing.any()
        assert tiers(sv, page, "accept", "analytics.test") == {"T3"}


def test_french_banner_is_clicked_by_text(req):
    g = req[(req.site_id == "pharmacy") & (req.state == "reject") & (req.kind == "page")]
    assert set(g.consent_status) == {"clicked"}


def test_hospital_without_banner(sv, req):
    assert tiers(sv, "hospital_depression", "none", "sharewidget.test") == {"T2"}   # page, no ID
    f = sv[(sv.page_id == "hospital_depression") & (sv.req_site == "fundraise.test")]
    assert set(f.tier) == {"T1"} and f.has_id.all()                                 # ID, no page
    assert not ((req.site_id == "hospital") & (req.kind == "page") & (req.state != "none")).any()   # skipped


def test_site_that_ignores_reject_and_base64_tracker(sv):
    assert tiers(sv, "charity_hiv", "reject", "analytics.test") == {"T3"}
    assert tiers(sv, "charity_hiv", "reject", "encoded.test") == {"T3"}             # base64(JSON) decoded


def test_banner_without_reject_button_is_reported():
    visits = pd.read_csv(OUT / "processed" / "visits.csv", keep_default_na=False)
    g = visits[(visits.site_id == "lender") & (visits.state == "reject") & (visits.kind == "page")]
    assert set(g.consent_status) == {"no_control"}


def test_site_wide_measurement_id_is_not_a_visitor_id(req):
    assert not any("G-TESTSITE01" in ids for ids in req.ids)


def test_harmless_cdn_is_tier_1(sv):
    assert set(sv[sv.req_site == "cdn.test"].tier) == {"T1"}


def test_fingerprinting_script_is_logged():
    fp = pd.read_csv(OUT / "processed" / "fingerprinting.csv")
    assert {"canvas.toDataURL", "canvas.getImageData"} <= set(fp[fp.script_site == "fp.test"].api)
    assert set(fp.site_id) == {"lender"}


def test_site_scores_match_design():
    s = pd.read_csv(OUT / "results" / "site_scores.csv", keep_default_na=False).set_index("site_id")
    assert s.loc["pharmacy", ["predictability", "manageability"]].tolist() == ["pass", "pass"]
    assert s.loc["charity", ["predictability", "manageability", "disassociability"]].tolist() == ["fail"] * 3
    assert s.loc["clinic", "pre_choice_worst_tier"] == "T3" and s.loc["clinic", "after_reject_worst_tier"] == "T2"
    assert s.loc["hospital", "manageability"] == "fail" and "PHIPA" in s.loc["hospital", "legal_benchmark"]
    assert s.loc["lender", "manageability"] == "fail"                               # tracking, no Reject offered
    assert "Law 25" in s.loc["pharmacy", "legal_benchmark"]


def test_inference_recovers_true_interests_and_control_persona_is_clean():
    inf = pd.read_csv(OUT / "results" / "inference_by_tracker.csv")
    base = inf[(inf.state == "none") & (inf.scope == "all") & (inf.protection == "baseline")]
    assert base.fp.sum() == 0                                                       # no wrong category assigned
    assert base[base.persona == "P4"].tp.sum() == 0 and base[base.persona == "P4"].predicted.eq("[]").all()
    p1 = base[(base.persona == "P1") & (base.entity == "adpixel.test")].iloc[0]
    assert {"mental_health", "debt"} <= set(json.loads(p1.predicted))
    summ = pd.read_csv(OUT / "results" / "inference_summary.csv").set_index(["state", "scope", "protection"])
    assert summ.loc[("none", "all", "domain_only"), "any_tracker_recall"] <= summ.loc[("none", "all", "baseline"), "any_tracker_recall"]


def test_manual_audit_agrees_with_extractor():
    m = pd.read_csv(OUT / "results" / "validation_extractor.csv")
    assert (m.precision == 1.0).all() and (m.recall == 1.0).all()


def test_release_contains_no_raw_identifier(req):
    text = (OUT / "release" / "requests_release.csv").read_text(encoding="utf-8")
    raw_ids = {v for ids in req.ids for v in ids}
    assert raw_ids and not any(v in text for v in raw_ids)
