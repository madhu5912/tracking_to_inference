"""Crawler: page visits under three consent states, and persona journeys.

Raw output, one folder per visit under outputs/raw/:
    capture.har   every request the browser made (standard HAR; open it in Chrome DevTools)
    visit.json    what we did and when: URL, title, consent click time, cookies, storage, status

Design notes
  * Recording is done by Playwright at the *browser-context* level (HAR), so requests from
    iframes, workers and navigator.sendBeacon are included. A page-level listener misses some.
  * Page crawl: a fresh browser profile for every visit, so nothing carries over.
  * Journeys: one persistent profile per persona and consent state, a new tab per page.
  * Requests are assigned to a step, and to "before/after the consent click", by timestamp.
  * Blocked sites (HTTP 403/429, bot walls) are recorded as status="blocked" and skipped.
    We never attempt to get around a CAPTCHA.
"""
from __future__ import annotations

import json
import re
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .config import Config, Page, Site
from .consent import detect_banner, find_control

BLOCK_TEXT = re.compile(r"verify (that )?you are (a )?human|are you a robot|unusual traffic|access denied|"
                        r"attention required|request blocked|pardon our interruption", re.I)

# Stretch goal (T4): log use of APIs commonly used for browser fingerprinting.
# Runs in every frame before any page script. Only counts calls; changes no behaviour.
FINGERPRINT_LOGGER = r"""
(() => {
  const log = (window.__t2i_fp = window.__t2i_fp || []);
  const note = (api) => {
    if (log.length >= 300) return;
    const m = (new Error().stack || '').match(/https?:\/\/[^\s)]+/g) || [];
    log.push({api, script: (m[m.length - 1] || '').replace(/:\d+:\d+$/, '')});
  };
  const wrap = (obj, name, api) => {
    if (!obj || !obj[name]) return;
    const orig = obj[name];
    obj[name] = function (...a) { note(api); return orig.apply(this, a); };
  };
  wrap(window.HTMLCanvasElement && HTMLCanvasElement.prototype, 'toDataURL', 'canvas.toDataURL');
  wrap(window.CanvasRenderingContext2D && CanvasRenderingContext2D.prototype, 'getImageData', 'canvas.getImageData');
  wrap(window.WebGLRenderingContext && WebGLRenderingContext.prototype, 'getParameter', 'webgl.getParameter');
  wrap(window.OfflineAudioContext && OfflineAudioContext.prototype, 'startRendering', 'audio.startRendering');
})();
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def exit_ip(cfg: Config) -> dict:
    """Ask a public service which IP/country we appear to come from (your VPN exit)."""
    url = (cfg.raw.get("vpn") or {}).get("ip_check_url")
    if not url:
        return {"checked": False}
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            d = json.loads(r.read())
        return {"checked": True, "ip": d.get("ip"), "country": d.get("country"), "region": d.get("region"),
                "city": d.get("city")}
    except Exception as e:
        return {"checked": True, "error": str(e)}


class Crawler:
    def __init__(self, cfg: Config, playwright):
        self.cfg = cfg
        self.sites = cfg.sites()
        self.pages = cfg.pages()
        b = cfg.browser
        self.browser = playwright.chromium.launch(
            headless=bool(b.get("headless", False)),
            executable_path=cfg.chrome_path,
            args=list(b.get("extra_args") or []))
        self._posts: dict[int, list] = {}             # request bodies collected per open context
        self._last_visit: dict[str, float] = {}       # site_id -> time of the last visit (politeness)

    def close(self):
        self.browser.close()

    # ------------------------------------------------------------------ helpers
    def _new_context(self, har_path: Path):
        b = self.cfg.browser
        w, h = b.get("viewport", [1366, 900])
        ctx = self.browser.new_context(
            record_har_path=str(har_path), record_har_content="omit",   # omit = no response bodies
            locale=b.get("locale", "en-CA"), timezone_id=b.get("timezone", "America/Toronto"),
            viewport={"width": w, "height": h})
        if self.cfg.crawl.get("record_fingerprinting", True):
            ctx.add_init_script(FINGERPRINT_LOGGER)
        # HAR "omit" mode also drops request bodies, and many trackers send their data by POST
        # (for example navigator.sendBeacon). Collect the bodies here and write them into the HAR on close.
        posts: list[dict] = []

        def on_request(r):
            if r.method in ("POST", "PUT"):
                try:
                    body = r.post_data
                except Exception:                      # binary body: keep a lossy text copy
                    body = (r.post_data_buffer or b"").decode("utf-8", "replace")
                posts.append({"url": r.url, "method": r.method, "body": body or ""})

        ctx.on("request", on_request)
        self._posts[id(ctx)] = posts
        return ctx

    def _close(self, ctx, har_path: Path):
        """Close the context (this writes the HAR), then add the request bodies we collected."""
        posts = self._posts.pop(id(ctx), [])
        ctx.close()
        if not posts or not har_path.exists():
            return
        har = json.loads(har_path.read_text(encoding="utf-8"))
        for e in har["log"]["entries"]:
            req = e["request"]
            if req["method"] in ("POST", "PUT") and not (req.get("postData") or {}).get("text"):
                hit = next((p for p in posts if p["url"] == req["url"] and p["method"] == req["method"]), None)
                if hit:
                    posts.remove(hit)                  # same URL posted twice: bodies are matched in order
                    req.setdefault("postData", {"mimeType": "", "params": []})["text"] = hit["body"]
        har_path.write_text(json.dumps(har), encoding="utf-8")

    def _polite_wait(self, site_id: str):
        gap = float(self.cfg.crawl.get("min_delay_same_site_s", 8))
        wait = self._last_visit.get(site_id, 0) + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        self._last_visit[site_id] = time.time()

    def _settle(self, page):
        """Wait and scroll so that late and scroll-triggered trackers fire."""
        c = self.cfg.crawl
        steps = int(c.get("scroll_steps", 4))
        page.wait_for_timeout(float(c["settle_s"]) * 500)            # first half of the settle time
        for _ in range(steps):
            try:
                page.mouse.wheel(0, 900)
            except Exception:
                break
            page.wait_for_timeout(float(c["settle_s"]) * 500 / max(steps, 1))

    def _storage(self, page) -> dict:
        """localStorage/sessionStorage of every frame, plus the fingerprint log."""
        out, fp = {}, []
        for fr in page.frames:
            try:
                data = fr.evaluate("""() => ({origin: location.origin,
                    local: Object.fromEntries(Object.entries(localStorage)),
                    session: Object.fromEntries(Object.entries(sessionStorage)),
                    fp: window.__t2i_fp || []})""")
            except Exception:       # sandboxed or cross-origin frame that refuses storage access
                continue
            out.setdefault(data["origin"], {"local": {}, "session": {}})
            out[data["origin"]]["local"].update(data["local"])
            out[data["origin"]]["session"].update(data["session"])
            fp.extend(data["fp"])
        return {"storage": out, "fingerprint_calls": fp}

    def _visit_step(self, ctx, pg: Page, site: Site, state: str, do_consent: bool) -> dict:
        """Open one page in a new tab, optionally make the consent choice, and record what happened."""
        c = self.cfg.crawl
        step = {"page_id": pg.page_id, "site_id": site.site_id, "url": pg.url, "category": pg.category,
                "state": state, "t_start_ms": now_ms(), "status": "ok",
                "consent": {"banner": "", "status": "not_attempted", "how": "", "t_click_ms": None}}
        page = ctx.new_page()
        try:
            resp = page.goto(pg.url, wait_until="domcontentloaded", timeout=float(c["nav_timeout_s"]) * 1000)
            step["http_status"] = resp.status if resp else None
            page.wait_for_timeout(2500)                       # give the banner time to render
            body = ""
            try:
                body = (page.title() + " " + page.inner_text("body", timeout=3000))[:3000]
            except Exception:
                pass
            if (resp and resp.status in (403, 429)) or BLOCK_TEXT.search(body):
                step["status"] = "blocked"                    # recorded and skipped, never bypassed
            else:
                step["consent"]["banner"] = detect_banner(page, site)
                step["title_before_choice"] = page.title()
                if do_consent and state in ("accept", "reject"):
                    loc, how = find_control(page, state, getattr(site, f"{state}_selector"))
                    if loc is None:
                        # A banner with no reject button is itself a finding (no real choice offered).
                        step["consent"]["status"] = "no_control" if step["consent"]["banner"] else "no_banner"
                    else:
                        step["consent"]["t_click_ms"] = now_ms()
                        loc.click(timeout=5000)
                        step["consent"].update(status="clicked", how=how)
                        page.wait_for_timeout(float(c.get("post_click_s", 4)) * 1000)
                        # Reload so we observe a full page load made *after* the choice.
                        page.reload(wait_until="domcontentloaded", timeout=float(c["nav_timeout_s"]) * 1000)
                self._settle(page)
            step["title"] = page.title()
            step["final_url"] = page.url
            step.update(self._storage(page))
        except Exception as e:
            step["status"] = "error"
            step["error"] = f"{type(e).__name__}: {e}"[:400]
        finally:
            try:
                page.close(run_before_unload=True)             # lets unload beacons fire
            except Exception:
                pass
            time.sleep(1.0)                                    # keep those beacons inside this step's time window
            step["t_end_ms"] = now_ms()
        return step

    @staticmethod
    def _write(folder: Path, record: dict):
        record["written_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        (folder / "visit.json").write_text(json.dumps(record, indent=1), encoding="utf-8")

    def _site_has_banner(self, site_id: str) -> bool | None:
        """What earlier no-interaction visits learned: True/False, or None if nothing is known yet."""
        seen = None
        for f in (self.cfg.out / "raw" / "pages").glob("*__none__r*/visit.json"):
            rec = json.loads(f.read_text(encoding="utf-8"))
            st = rec["steps"][0]
            if st["site_id"] == site_id and st["status"] == "ok":
                if st["consent"]["banner"]:
                    return True
                seen = False
        return seen

    # --------------------------------------------------------------- page crawl
    def crawl_pages(self, limit: int | None = None, retry_errors: bool = False, only_site: str | None = None):
        c = self.cfg.crawl
        tasks = [(rep, state, pg) for state in c["consent_states"]          # all "none" visits first:
                 for rep in range(1, int(c["repeats"]) + 1)                 # they tell us which sites have banners
                 for pg in self.pages.values()
                 if not only_site or pg.site_id == only_site]
        done = skipped = 0
        for rep, state, pg in tasks:
            if limit is not None and done >= limit:
                break
            vid = f"{pg.page_id}__{state}__r{rep}"
            folder = self.cfg.out / "raw" / "pages" / vid
            if (folder / "visit.json").exists():                             # resume support
                prev = json.loads((folder / "visit.json").read_text(encoding="utf-8"))
                if not (retry_errors and prev["steps"][0]["status"] == "error"):
                    continue
            site = self.sites[pg.site_id]
            if (state != "none" and c.get("skip_choice_states_if_no_banner", True)
                    and self._site_has_banner(site.site_id) is False):
                skipped += 1
                continue
            folder.mkdir(parents=True, exist_ok=True)
            self._polite_wait(site.site_id)
            ctx = self._new_context(folder / "capture.har")
            step = self._visit_step(ctx, pg, site, state, do_consent=True)
            try:
                step["cookies"] = ctx.cookies()
            except Exception:
                step["cookies"] = []
            self._close(ctx, folder / "capture.har")                         # HAR is written here
            self._write(folder, {"kind": "page", "visit_id": vid, "state": state, "repeat": rep, "steps": [step]})
            done += 1
            print(f"  [{done}] {vid:<50} {step['status']:<8} banner={step['consent']['banner'] or '-':<13} "
                  f"consent={step['consent']['status']}")
        if skipped:
            print(f"  skipped {skipped} reject/accept visits on sites where no banner was found")
        return done

    # ----------------------------------------------------------------- journeys
    def crawl_journeys(self, retry_errors: bool = False):
        done = 0
        for persona, page_ids in self.cfg.personas().items():
            for state in self.cfg.crawl["consent_states"]:
                jid = f"{persona}__{state}"
                folder = self.cfg.out / "raw" / "journeys" / jid
                if (folder / "visit.json").exists() and not retry_errors:
                    continue
                folder.mkdir(parents=True, exist_ok=True)
                ctx = self._new_context(folder / "capture.har")
                steps, chosen = [], set()
                for pid in page_ids:
                    pg = self.pages[pid]
                    site = self.sites[pg.site_id]
                    self._polite_wait(site.site_id)
                    # A real visitor answers each site's banner once, on first arrival.
                    step = self._visit_step(ctx, pg, site, state, do_consent=site.site_id not in chosen)
                    if step["consent"]["status"] == "clicked":
                        chosen.add(site.site_id)
                    steps.append(step)
                try:
                    cookies = ctx.cookies()
                except Exception:
                    cookies = []
                self._close(ctx, folder / "capture.har")
                for s in steps:
                    s["cookies"] = cookies                # one shared profile -> one cookie jar
                self._write(folder, {"kind": "journey", "visit_id": jid, "persona": persona, "state": state,
                                     "steps": steps})
                done += 1
                ok = sum(s["status"] == "ok" for s in steps)
                print(f"  journey {jid:<22} {ok}/{len(steps)} pages ok")
        return done


def log_run(cfg: Config, command: str, extra: dict | None = None):
    """Append one line per run: when, what, and which exit IP (so geography is auditable)."""
    cfg.out.mkdir(parents=True, exist_ok=True)
    rec = {"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "command": command,
           "exit_ip": exit_ip(cfg), **(extra or {})}
    with (cfg.out / "run_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return rec
