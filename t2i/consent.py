"""Consent-banner detection and clicking.

Order of precedence when looking for the Accept / Reject control:
  1. the site's own "consent recipe" from sites.csv (accept_selector / reject_selector)
  2. known consent-management platforms (CMPs), by their stable element ids
  3. a generic text match on buttons/links (English and French)

A click found by (3) is logged as cmp="generic-text" so you can verify those sites by hand.
Nothing here tries to defeat a CAPTCHA or bot wall: blocked sites are recorded and skipped.
"""
from __future__ import annotations

import re

# CMP name -> selectors. Playwright CSS selectors pierce open shadow DOM (needed for Usercentrics).
CMP_RECIPES: dict[str, dict[str, list[str]]] = {
    "onetrust":     {"accept": ["#onetrust-accept-btn-handler"],
                     "reject": ["#onetrust-reject-all-handler", ".ot-pc-refuse-all-handler"]},
    "cookiebot":    {"accept": ["#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
                                "#CybotCookiebotDialogBodyButtonAccept"],
                     "reject": ["#CybotCookiebotDialogBodyButtonDecline"]},
    "didomi":       {"accept": ["#didomi-notice-agree-button"],
                     "reject": ["#didomi-notice-disagree-button", ".didomi-continue-without-agreeing"]},
    "trustarc":     {"accept": ["#truste-consent-button"],
                     "reject": ["#truste-consent-required"]},
    "usercentrics": {"accept": ["[data-testid='uc-accept-all-button']"],
                     "reject": ["[data-testid='uc-deny-all-button']"]},
    "osano":        {"accept": [".osano-cm-accept-all"],
                     "reject": [".osano-cm-deny", ".osano-cm-denyAll"]},
    "cookieyes":    {"accept": [".cky-btn-accept"],
                     "reject": [".cky-btn-reject"]},
    "complianz":    {"accept": [".cmplz-accept"],
                     "reject": [".cmplz-deny"]},
    "termly":       {"accept": ["[data-tid='banner-accept']"],
                     "reject": ["[data-tid='banner-decline']"]},
    "quantcast":    {"accept": [".qc-cmp2-summary-buttons button[mode='primary']"],
                     "reject": [".qc-cmp2-summary-buttons button[mode='secondary']"]},
}

# Anchored (^...$) so that "Accept" does not match "Accept and continue to checkout".
GENERIC_TEXT = {
    "accept": re.compile(
        r"^\s*(accept( all)?( cookies)?|allow( all)?( cookies)?|i accept|i agree|agree|got it|ok(ay)?|"
        r"tout accepter|accepter( tout)?|accepter les t[ée]moins|j.accepte)\s*$", re.I),
    "reject": re.compile(
        r"^\s*(reject( all)?( cookies)?|decline( all)?|deny( all)?|refuse( all)?|"
        r"(only |use )?necessary( cookies)?( only)?|tout refuser|refuser( tout)?|"
        r"continuer sans accepter|non merci|no thanks)\s*$", re.I),
}


def _visible(locator) -> bool:
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except Exception:           # frame detached or navigating: treat as not visible
        return False


def find_control(page, action: str, site_selector: str = ""):
    """Return (locator, how) for the accept/reject control, or (None, "")."""
    assert action in ("accept", "reject")
    frames = page.frames         # banners often live inside an iframe, so search every frame
    if site_selector:
        for fr in frames:
            loc = fr.locator(site_selector)
            if _visible(loc):
                return loc.first, "site-recipe"
    for cmp_name, recipe in CMP_RECIPES.items():
        for sel in recipe[action]:
            for fr in frames:
                loc = fr.locator(sel)
                if _visible(loc):
                    return loc.first, cmp_name
    for fr in frames:
        for role in ("button", "link"):
            try:
                loc = fr.get_by_role(role, name=GENERIC_TEXT[action])
            except Exception:
                continue
            if _visible(loc):
                return loc.first, "generic-text"
    return None, ""


def detect_banner(page, site=None) -> str:
    """Return how a banner was recognised ("" when none is visible)."""
    for action in ("accept", "reject"):
        sel = getattr(site, f"{action}_selector", "") if site else ""
        _, how = find_control(page, action, sel)
        if how:
            return how
    return ""
