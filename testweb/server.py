"""Local test web: six fake websites and seven fake third parties, all served from 127.0.0.1.

Purpose: a controlled environment where the *right answer is known*, so the whole
pipeline (crawler -> extractor -> tiers -> inference -> what-if) can be verified
without touching a real website. tests/test_demo_e2e.py asserts the behaviours below.

The browser reaches these hosts through the Chromium flag
    --host-resolver-rules=MAP *.test 127.0.0.1
(set in testweb/config_demo.yaml). No real DNS or internet is involved.

Site            Banner                    Designed behaviour (ground truth)
--------------  ------------------------  ------------------------------------------------------------
clinic.test     OneTrust-style ids        analytics: always sends page URL+title; adds an ID only after Accept
                                          pixel: sends page URL + ID before any choice; stops after Reject
pharmacy.test   French text buttons       compliant: nothing before a choice, nothing after Reject
hospital.test   none                      share widget gets page URL+title, no ID; fundraising gets an ID, no page
charity.test    CookieYes-style classes   IGNORES Reject: analytics keeps sending URL + ID; base64-encoded tracker
lender.test     "OK" only (no Reject)     pixel before any choice; third-party canvas fingerprinting script
news.test       OneTrust-style ids        same tags as clinic.test, control pages only
"""
from __future__ import annotations

import http.server
import json
import socketserver
import sys

PORT = 8000

# path -> (title, body text)
PAGES = {
    "clinic.test": {
        "/": ("Wellness Clinic", "General services and opening hours."),
        "/mental-health/depression-treatment": ("Depression treatment options | Wellness Clinic",
                                                "Therapy and medication for depression."),
        "/fertility/ivf-consultation": ("IVF consultation | Wellness Clinic", "Book a fertility consultation."),
    },
    "pharmacy.test": {
        "/": ("Pharmacie du Coin", "Heures d'ouverture et circulaires."),
        "/recherche?q=metformine+diabete": ("Résultats de recherche : metformine diabete",
                                            "Metformine pour le diabète de type 2."),
        "/sante-sexuelle/depistage-its": ("Dépistage des ITS | Pharmacie du Coin",
                                          "Dépistage confidentiel des infections transmissibles sexuellement."),
    },
    "hospital.test": {
        "/about": ("About us | City Hospital", "Our history and leadership."),
        "/health-info/depression": ("Depression | City Hospital", "Signs, symptoms and treatment of depression."),
        "/health-info/diabetes-management": ("Diabetes management | City Hospital",
                                             "Managing blood sugar and insulin."),
    },
    "charity.test": {
        "/": ("Community Health Charity", "Our mission and how to donate."),
        "/support/hiv-testing": ("HIV testing and support | Community Health Charity",
                                 "Free and confidential HIV testing."),
        "/support/anxiety-support-groups": ("Anxiety support groups | Community Health Charity",
                                            "Weekly peer support for anxiety."),
    },
    "lender.test": {
        "/": ("QuickLoans", "Personal loans and rates."),
        "/debt-consolidation/credit-counselling": ("Credit counselling and debt consolidation | QuickLoans",
                                                   "Struggling with debt? Talk to a counsellor."),
    },
    "news.test": {
        "/": ("Daily News", "Headlines."),
        "/weather/toronto": ("Toronto weather | Daily News", "Forecast for Toronto."),
        "/sports/hockey": ("Hockey scores | Daily News", "Last night's games."),
    },
}

# Per-site tag behaviour, read by the page script below.
SITE_CFG = {
    "clinic.test":   {"banner": "onetrust",  "analytics": "consent_mode", "pixel": "until_reject"},
    "news.test":     {"banner": "onetrust",  "analytics": "consent_mode", "pixel": "until_reject"},
    "pharmacy.test": {"banner": "french",    "analytics": "after_accept", "pixel": "after_accept"},
    "hospital.test": {"banner": "none",      "share": True, "fundraise": True},
    "charity.test":  {"banner": "cookieyes", "analytics": "always_id", "encoded": True},
    "lender.test":   {"banner": "ok_only",   "pixel": "until_reject", "fingerprint": True},
}

THIRD_PARTIES = {"analytics.test", "adpixel.test", "sharewidget.test", "fundraise.test",
                 "encoded.test", "fp.test", "cdn.test"}

BANNERS = {
    "onetrust": '<div id="banner"><button id="onetrust-reject-all-handler" data-c="reject">Reject All</button>'
                '<button id="onetrust-accept-btn-handler" data-c="accept">Accept All Cookies</button></div>',
    "french": '<div id="banner"><button data-c="reject">Tout refuser</button>'
              '<button data-c="accept">Tout accepter</button></div>',
    "cookieyes": '<div id="banner"><button class="cky-btn-reject" data-c="reject">Reject</button>'
                 '<button class="cky-btn-accept" data-c="accept">Accept</button></div>',
    "ok_only": '<div id="banner">We use cookies. <button data-c="accept">OK</button></div>',
    "none": "",
}

PAGE_SCRIPT = r"""
const CFG = __CFG__;
const T = (h) => 'http://' + h + ':__PORT__';
const getCookie = (n) => (document.cookie.match('(?:^|; )' + n + '=([^;]*)') || [])[1];
const setCookie = (n, v) => { document.cookie = n + '=' + v + ';path=/;max-age=31536000'; };
const rand = () => Math.random().toString(36).slice(2, 12) + Math.random().toString(36).slice(2, 8);
const consent = () => localStorage.getItem('consent');           // 'accept' | 'reject' | null
function id(name, make) { let v = getCookie(name); if (!v) { v = make(); setCookie(name, v); } return v; }

function analytics() {                                            // mimics a Google-Analytics-style tag
  const mode = CFG.analytics; if (!mode) return;
  const c = consent();
  if (mode === 'after_accept' && c !== 'accept') return;
  let q = 'v=2&tid=G-TESTSITE01&dl=' + encodeURIComponent(location.href) + '&dt=' + encodeURIComponent(document.title);
  if (mode === 'always_id' || c === 'accept') {
    const ga = id('_ga', () => 'GA1.1.' + Math.floor(Math.random() * 1e9) + '.' + Math.floor(Date.now() / 1000));
    q += '&cid=' + ga.split('.').slice(2).join('.');              // the tag sends only part of the cookie value
  }
  new Image().src = T('analytics.test') + '/g/collect?' + q;
}
function pixel() {                                                // mimics a Meta-Pixel-style tag (POST + JSON)
  const mode = CFG.pixel; if (!mode) return;
  const c = consent();
  if (mode === 'after_accept' && c !== 'accept') return;
  if (mode === 'until_reject' && c === 'reject') return;
  const fbp = id('_fbp', () => 'fb.1.' + Date.now() + '.' + Math.floor(Math.random() * 1e10));
  navigator.sendBeacon(T('adpixel.test') + '/tr', JSON.stringify(
    {ev: 'PageView', dl: location.href, fbp: fbp, cd: {content_name: document.title}}));
}
function share() {                                                // share widget: page URL + title, no ID
  if (!CFG.share) return;
  fetch(T('sharewidget.test') + '/pview?event=pview&url=' + encodeURIComponent(location.href) +
        '&title=' + encodeURIComponent(document.title), {mode: 'no-cors'});
}
function fundraise() {                                            // fundraising: an ID but nothing about the page
  if (!CFG.fundraise) return;
  const cid = id('fundraise_cid', () => 'fr' + rand());
  fetch(T('fundraise.test') + '/ping?cid=' + cid + '&v=7', {mode: 'no-cors', referrerPolicy: 'no-referrer'});
}
function encoded() {                                              // hides its payload in base64
  if (!CFG.encoded) return;
  const uid = id('enc_uid', () => 'u' + rand());
  new Image().src = T('encoded.test') + '/e?d=' + encodeURIComponent(btoa(JSON.stringify({u: location.href, uid: uid})));
}
function fingerprint() {
  if (!CFG.fingerprint) return;
  const s = document.createElement('script'); s.src = T('fp.test') + '/fp.js'; document.head.appendChild(s);
}
function fire() { analytics(); pixel(); share(); fundraise(); encoded(); }
fire(); fingerprint();
document.querySelectorAll('#banner [data-c]').forEach((b) => b.addEventListener('click', () => {
  localStorage.setItem('consent', b.dataset.c);
  document.getElementById('banner').remove();
  fire();                                                         // real CMPs re-run tags after a choice
}));
if (consent() && document.getElementById('banner')) document.getElementById('banner').remove();
"""

FP_JS = r"""
(() => {  // canvas fingerprinting: draw text, read the pixels back, send only a hash-like value
  const c = document.createElement('canvas'); const x = c.getContext('2d');
  x.font = '14px Arial'; x.fillText('t2i-fingerprint-test', 2, 15);
  const d = c.toDataURL(); x.getImageData(0, 0, 10, 10);
  let h = 0; for (let i = 0; i < d.length; i++) h = (h * 31 + d.charCodeAt(i)) >>> 0;
  new Image().src = 'http://fp.test:__PORT__/collect?fph=' + h;
})();
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):          # keep the console quiet
        pass

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        host = self.headers.get("Host", "").split(":")[0]
        if host == "fp.test" and self.path.startswith("/fp.js"):
            return self._send(200, FP_JS.replace("__PORT__", str(PORT)).encode(), "application/javascript")
        if host == "cdn.test":
            return self._send(200, b"/* harmless static file */", "application/javascript")
        if host in THIRD_PARTIES:
            return self._send(204)
        pages = PAGES.get(host)
        if not pages or self.path not in pages:
            return self._send(404, b"not found")
        title, text = pages[self.path]
        cfg = SITE_CFG[host]
        script = PAGE_SCRIPT.replace("__CFG__", json.dumps(cfg)).replace("__PORT__", str(PORT))
        html = (f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title>"
                f"<meta name='description' content='{text}'>"
                f"<script src='http://cdn.test:{PORT}/lib.js'></script></head>"
                f"<body><h1>{title.split(' | ')[0]}</h1><p>{text}</p><div style='height:3000px'></div>"
                f"{BANNERS[cfg['banner']]}<script>{script}</script></body></html>")
        self._send(200, html.encode("utf-8"))

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._send(204)


def serve(port: int = PORT):
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    socketserver.ThreadingTCPServer.daemon_threads = True
    return socketserver.ThreadingTCPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    with serve(int(sys.argv[1]) if len(sys.argv) > 1 else PORT) as srv:
        print(f"test web listening on 127.0.0.1:{PORT}  (Ctrl+C to stop)")
        srv.serve_forever()
