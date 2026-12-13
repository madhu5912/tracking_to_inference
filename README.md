# From Tracking to Inference — Supporting Materials

**What third parties can learn about Canadians' sensitive interests, with and without consent.**

A privacy and compliance audit of 40 Canadian websites. It measures what each site sends to third parties from sensitive pages (mental health, sexual health, fertility, chronic conditions, debt), tests whether the visitor's consent choice changes that, and measures what a third party could infer from the data it received.

This folder is the **supporting-materials** deliverable: the tool's source code, its tests, the input datasets, the measurement framework, the generated results and a shareable dataset.

Everything collected is publicly observable (OSINT): it is what any visitor's browser sends. The "visitors" are scripted bots, so no real person's browsing is recorded.

---

## 1. Introduction

| If you want to… | Open |
|---|---|
| Read the findings | The Technical Report; the numbers behind it are in `outputs/results/summary.md` |
| Understand exactly how each number is defined | [`docs/FRAMEWORK.pdf`](docs/FRAMEWORK.pdf) |
| See what each file is and where it came from | Section 4 below |
| Set it up and check that the tool works | Section 5: Ubuntu setup, then 5A (about 15 minutes, no live websites) |
| Inspect the measured data | `outputs/release/requests_release.csv` (all 41,787 requests, identifiers hashed) |

---

## 2. What the project did, end to end

```
 data/ sites.csv, pages.csv, personas.yaml, training set, tracker lists
        |
 [1] preflight   checks packages, inputs, labels, browser, VPN exit country
 [2] crawl       every page x 3 consent states (none / reject / accept) x 2 repeats, fresh profile each
 [3] journeys    4 bot personas browse their pages in one profile, once per consent state
        |            -> outputs/raw/  (PRIVATE: cookies, exit IP — not included here)
 [4] extract     one row per third-party request, decoded, tiered T1 / T2 / T3
 [5] train       interest classifier trained on a SEPARATE labelled set
 [6] infer       per company: which sensitive interests can it infer? + 4 what-if protections
 [7] analyze     H1-H4 tests, NIST / LINDDUN / legal scoring per site, figures
 [8] validate    extractor vs a manual DevTools audit; Cohen's kappa for the page labels
 [9] release     shareable dataset with identifiers replaced by salted hashes
```

| Step | What was done | Result |
|---|---|---|
| Sample | 40 sites in three groups: 15 commercial (11 Ontario, 4 Quebec), 14 Ontario public hospitals, 11 health non-profits | 106 pages: 66 sensitive, 40 control |
| Labelling | Both members labelled every page independently, then agreed a final category | Cohen's κ = 0.794 (raw agreement 0.84) |
| Training set | 107 real pages from sites **outside** the sample, so the classifier test is not inflated | `data/training_collected.csv` |
| Crawl | Playwright + Chromium on an Ubuntu virtual machine, Toronto VPN exit, 20 s settle, staged scroll, POST/beacon bodies captured; 8–9 December 2026 | 429 page-loads, all completed; 41,787 third-party requests |
| Extraction | Payloads decoded (URL-encoding, nested JSON, base64); page path/title/search matched; identifier rule applied | Tiers T1 / T2 / T3 per request |
| Inference | TF-IDF + logistic regression; per company, only that company's T2/T3 data | Held-out accuracy 71.7%; grouped cross-validation 88.8% |
| Validation | Manual Chrome DevTools audit of 16 page-loads across 14 sites, compared with the extractor | Third-party domains captured at 0.94 precision / 0.99 recall |
| Consent checks | Banners inspected by hand on the six sites without a usable first-layer Reject, in English and French | Three tiers of unequal refusal (see the report) |
| Release | Identifiers salted-hashed, request URLs dropped, built-in leak check | `outputs/release/requests_release.csv` |

### Headline results (full numbers in `outputs/results/summary.md`)

- **H1:** of 66 sensitive pages loaded with no interaction, 62 (94%) sent page-revealing data to a third party and 59 (89%) sent it with a persistent identifier; all 14 hospitals did so.
- **Who receives it:** 62 companies; Google on 34 of the 39 sites that have sensitive pages, Microsoft on 14, ByteDance (TikTok) on 8.
- **H3:** 30 of 40 sites showed no consent banner; only 4 offered a first-layer Reject, and on 7 of the 9 pages where Reject could be clicked the leakage continued.
- **H2:** from tracker data alone, interests were inferred at 0.714 precision and 1.0 any-tracker recall; 27 companies could infer at least one.
- **H4:** reducing requests to the domain cut inference reach from 27 companies to 14; honouring Reject cut it only to 25.

---

## 3. Final-run configuration

The values used for the reported results (all in `config.yaml`; full table in `docs/FRAMEWORK.pdf`, section 7):

| Setting | Value |
|---|---|
| Repeats per page and consent state | 2, each in a fresh browser profile (the minimum the identifier rule needs; the two agreed closely, mean Jaccard 0.98) |
| Wait after load / after a consent click | 20 s / 4 s |
| Scrolling | 4 staged steps |
| Politeness gap between visits to one site | 8 s |
| Sites without a banner | crawled in "none" only |
| Classifier threshold | 0.5, fixed before the crawl and never tuned on results |
| Exit | Canadian VPN (Toronto), logged per run |
| Operating system | **Ubuntu Linux (virtual machine)** for the crawl, the persona journeys and every analysis command; the manual DevTools audit was done separately in Chrome on the Windows host |
| Browser | Playwright's Chromium, visible (not headless), because fewer sites block a visible browser |

---

## 4. File map: what each file is and where it came from

### Documentation
| Path | What it is | Derived from |
|---|---|---|
| `README.md` | This guide: project overview, file map and steps to reproduce the results | Written by the team |
| `docs/FRAMEWORK.pdf` | Measurement framework: scope and threat model, consent states, tier and identifier rules, metric formulas, what-if protections, NIST / LINDDUN / legal mapping, final-run parameters | Written by the team; fixed before the crawl |

### Inputs (`data/`)
| Path | What it is | Derived from |
|---|---|---|
| `sites.csv` | The 40-site sample: group, province, optional consent recipe | Hand-chosen; group and province set the legal benchmark |
| `pages.csv` | 106 pages with **both members' independent labels** (`label_a`, `label_b`) and the agreed `category` | Hand-labelled; kappa is computed from the two label columns |
| `personas.yaml` | 4 scripted bot journeys (3 sensitive, 1 control), the ground truth for inference | Hand-written |
| `manual_audit.csv` | The manual DevTools audit: 16 visits, one row per third-party domain with `reveals_page` and `has_identifier` | Recorded by hand; tidied before validation (page/state filled in from block headers, two impossible `0,1` codes set to `0,0`, one shifted row fixed — no observation changed) |
| `manual_audit_template.csv` | Blank template for the audit | Written by the team |
| `training_pages.csv` | Seed classifier texts | Written by the team |
| `training_urls.csv` | Labelled URLs from sites outside the sample | Hand-chosen (prevents train/test leakage) |
| `training_collected.csv` | 107 real page texts fetched from `training_urls.csv` | `python -m t2i build-training` |
| `trackers/trackers.json` | Domain → company and tracking flag | DuckDuckGo Tracker Radar + Disconnect lists |

### Code
| Path | What it is |
|---|---|
| `t2i/` | The tool, one module per stage (code map in section 7) |
| `tests/` | 53 automated tests: 39 unit tests and 14 end-to-end tests |
| `testweb/` | Six local fake websites with known behaviour, used by the demo and the end-to-end tests (not real sites; `.test` domains) |
| `config.yaml`, `requirements.txt`, `.gitignore` | Settings, pinned dependencies, ignore rules |

### Outputs (`outputs/`)
| Path | What it is | Produced by |
|---|---|---|
| `results/summary.md` | H1–H4 with the numbers behind each | `analyze` |
| `results/page_by_state.csv` | Per page and consent state: third-party, T2 and T3 counts (median over repeats) | `analyze` |
| `results/site_scores.csv` | Per site: banner, Reject offered, worst tier per state, NIST scores, legal benchmark, indicators | `analyze` |
| `results/exposure_graph.csv` | Which company received which sensitive category, at which tier, in which state | `analyze` |
| `results/stability.csv` | Run-to-run agreement between repeats (Jaccard) | `analyze` |
| `results/inference_by_tracker.csv`, `inference_summary.csv` | Per-company inference, and precision / recall / reach for every state and protection | `infer` |
| `results/classifier_cv.csv`, `classifier_heldout.csv`, `classifier_heldout_pages.csv` | Classifier cross-validation and held-out test | `train` |
| `results/validation_extractor.csv`, `validation_disagreements.csv` | Extractor precision/recall against the manual audit, and every disagreement | `validate` |
| `results/figures/fig1–fig4.png` | Tiers by consent state; top recipients; inference by state; what-if protections | `analyze` |
| `processed/visits.csv` | Every page-load with status, banner and consent result | `extract` |
| `processed/fingerprinting.csv` | Fingerprinting-capable API calls per script (stretch goal T4) | `extract` |
| `release/requests_release.csv` | All 41,787 third-party requests, identifiers replaced by salted hashes, request URLs dropped | `release` |

---

## 5. Reproducing the work

All runs for this study were made on **Ubuntu Linux**, so the setup below is for Ubuntu. Requirements: **Python 3.11–3.13**, about 1 GB of disk for the browser, and internet access for the package and browser downloads.

### Setup on Ubuntu

```bash
# 1. System packages
sudo apt update
sudo apt install -y python3 python3-venv python3-pip unzip

# 2. Get the project and enter its folder (the folder that contains this README)
git clone <repository URL>      # or download and unzip it
cd <project folder>

# 3. Virtual environment and Python packages
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

# 4. Chromium for Playwright, plus the system libraries it needs
python -m playwright install chromium
sudo "$(which python)" -m playwright install-deps chromium
```

**If `pip` is not found, or install fails inside the virtual environment.** This is the most common setup problem on a fresh Ubuntu machine.

- **Always install with `python -m pip`, not `pip` or `pip3`.** Inside an activated `.venv`, `python` is the environment's own interpreter, so `python -m pip` always installs into the right place. A bare `pip` may not exist in the environment, or may point at the system Python.
- **`pip: command not found` (or `No module named pip`) after `source .venv/bin/activate`.** The environment was created before `python3-venv` / `python3-pip` were installed, so it has no pip. Rebuild it:
  ```bash
  deactivate                                   # ignore the error if no environment is active
  rm -rf .venv
  sudo apt install -y python3-venv python3-pip
  python3 -m venv .venv
  source .venv/bin/activate
  python -m pip install --upgrade pip
  python -m pip install -r requirements.txt
  ```
- **`error: externally-managed-environment`.** You are installing into the system Python, which means the environment is not active. Run `source .venv/bin/activate` (the prompt should start with `(.venv)`), then retry. Do not use `--break-system-packages`.
- **Python 3.14** (newer Ubuntu releases). If a package fails to build or install, create the environment on Python 3.12 with uv instead:
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh     # then open a new terminal
  uv venv --python 3.12 .venv
  source .venv/bin/activate
  uv pip install -r requirements.txt
  ```
  Python 3.11–3.13 is the tested range.
- **Check that it worked:** `which python` should end in `.venv/bin/python` inside the project folder, and `python -m pip --version` should mention `.venv`.

**Other setup notes**

- **Check the Python version first** with `python3 --version`. Ubuntu 24.04 ships Python 3.12, which works. Ubuntu 22.04 ships 3.10, which is too old: install 3.11 with `sudo apt install -y python3.11 python3.11-venv` and create the environment with `python3.11 -m venv .venv` in step 3.
- **Every new terminal:** `cd <project folder> && source .venv/bin/activate` before running any `python -m t2i` command.
- **Display:** the tests and the demo run a headless browser and need no screen. The real crawl and the persona journeys open a visible browser (`headless: false` in `config.yaml`), so run them from the Ubuntu desktop session. On a machine without a display, install Xvfb (`sudo apt install -y xvfb`) and prefix the command, for example `xvfb-run -a python -m t2i crawl`.
- **If the Chromium download is blocked,** install Google Chrome and point the tool at it: `export T2I_CHROME=/usr/bin/google-chrome`.
- **Other systems:** the code uses only cross-platform libraries, and the same steps work on macOS; on Windows, activate with `.venv\Scripts\Activate.ps1`. Only Ubuntu was used for the reported results.

### A. Verify the tool (offline, about 15 minutes)

```bash
python -m pytest -q        # 39 unit tests pass; the 14 end-to-end tests are skipped until the demo has run
python -m t2i demo         # starts the six test websites and runs the whole pipeline on them -> outputs_demo/
python -m pytest -q        # now all 53 tests run, checking every stage against the known right answers
```
The test web has six sites: one that honours Reject (clinic.test), one that ignores Reject and hides its payload in base64 (charity.test), one with no banner (hospital.test), one with an “OK”-only banner and a canvas-fingerprinting script (lender.test), one with a French banner (pharmacy.test), and one with control pages only (news.test).

### B. Re-run the parts that work from the included data

```bash
python -m t2i train        # reproduces the classifier cross-validation (88.8%) from data/
python -m t2i validate     # reproduces the label agreement (kappa 0.794) from data/pages.csv
```
These leave the shipped results unchanged. The held-out classifier test and the extractor validation need the processed captures, which are not included (section 6).

### C. Re-run the full study

The full crawl reaches live websites and runs for many hours, so follow these steps **in order**. Steps 1 and 2 are only needed for the crawl and the persona journeys. The tests, the demo, `train` and `validate` work offline, without a VPN.

#### Step 1 — Stop the machine from sleeping

If the machine (or the screen) sleeps, suspends or hibernates during a crawl, the browser stops, the VPN usually drops, and the visit in progress is lost or captured from the wrong network. Turn sleep off **before** you start, on every machine involved.

**On the Ubuntu machine that runs the crawler.** Either use the GUI:

- *Settings → Power*: set **Screen Blank** to **Never** and **Automatic Suspend** to **Off** (both "on battery" and "plugged in", if shown).
- *Settings → Privacy & Security → Screen Lock*: turn **Automatic Screen Lock** off.

or the same settings from a terminal (GNOME desktop):

```bash
gsettings set org.gnome.desktop.session idle-delay 0                                    # screen never blanks
gsettings set org.gnome.desktop.screensaver lock-enabled false                          # no automatic lock
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing'       # no suspend on AC power
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-battery-type 'nothing'  # no suspend on battery
```

For extra safety, run the long commands under `systemd-inhibit`. It blocks sleep only while the command runs and changes no settings:

```bash
systemd-inhibit --what=idle:sleep --why="t2i crawl" python -m t2i crawl
```

To rule out suspend and hibernate system-wide for the duration of the study, mask them, and **undo it afterwards**:

```bash
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target     # before the crawl
sudo systemctl unmask sleep.target suspend.target hibernate.target hybrid-sleep.target   # after the crawl
```

**If Ubuntu runs in a virtual machine,** the host computer must stay awake too. When the host sleeps, the VM is paused even if Ubuntu's own settings are correct.

- *Windows host*: Settings → System → Power (& battery) → set **Screen** and **Sleep** to **Never**. On a laptop, also set the lid-close action to **Do nothing** and keep it plugged in.
- *macOS host*: System Settings → Lock Screen / Battery: prevent automatic sleep while on power. Or keep a Terminal open running `caffeinate -dimsu` for as long as the crawl runs.
- Do not save or suspend the VM, and do not let the host restart for updates during the crawl.

#### Step 2 — Connect the VPN to a Canadian exit

A site decides what to send to third parties partly from where your IP address is, so the crawl must come from Canada to reproduce this study. Connect the VPN **after** Step 1 and **before** `preflight`, and keep the **same exit for the whole run**.

1. Connect the VPN to a Canadian city. **Toronto** was used, with Windscribe; any provider works.
2. **Turn off the VPN's DNS-level ad/tracker blocking.** It blocks the very trackers being measured and undercounts the tiers. In Windscribe this is **R.O.B.E.R.T.**
3. **Leave the VPN's firewall / kill switch on.** In Windscribe, set Firewall to **Always On**. If the tunnel drops, traffic then stops instead of silently going out on your home connection.
4. **Where to run the VPN.** It can run inside the Ubuntu machine, or on the host of a VM that uses the default **NAT** network mode. A **bridged** VM network can bypass the host's VPN. Either way, Step 3 confirms what the crawler actually sees.

Without a Canadian exit the crawl still runs, but from wherever your machine appears to be. An EU exit, for example, shows GDPR banners that Canadian visitors never see, so the results will not match the report.

#### Step 3 — Confirm, then crawl

Activate the environment in each new terminal first (`cd <project folder> && source .venv/bin/activate`).

| # | Command | What to check |
|---|---|---|
| 1 | `python -m t2i preflight` | No FAIL lines (packages, inputs, labels, browser), and **"Exit IP is in CA" shows PASS**. A WARN there means the traffic is not leaving through Canada: go back to Step 2 before crawling anything. |
| 2 | `python -m t2i crawl --site <site_id>` | Try one site first (e.g. `jeancoutu`); check the `banner=` and `consent=` columns |
| 3 | `python -m t2i crawl` | Long run (wrap it in `systemd-inhibit`, Step 1). It prints the exit IP as it starts, so check it says Canada. Safe to stop and restart, because it resumes |
| 4 | `python -m t2i journeys` | Every persona page shows ok |
| 5 | `python -m t2i all` | Runs extract, train, infer, analyze and validate (offline; the VPN can be off) |
| 6 | `python -m t2i release` | Writes the shareable dataset |

`<site_id>` is any value from the first column of `data/sites.csv` (list them with `grep -v '^#' data/sites.csv | cut -d, -f1`). A page-load takes about 25 s with no interaction and about 30 s with a consent click, plus an 8 s gap between visits to the same site. In the final run, the 429 page-loads came to roughly 4–5 hours of browser time, and the persona journeys took under an hour more. Plan for a day, so that any interruption can be resumed.

#### If the run is interrupted (sleep, VPN drop, reboot)

The crawler checks the exit IP only when a run starts, not during it. So do this every time a run stops unexpectedly, or whenever you notice the VPN has disconnected:

1. Stop the crawler (Ctrl+C) if it is still running.
2. Reconnect the VPN to the **same** Canadian city and run `python -m t2i preflight` again. "Exit IP is in CA" must show PASS.
3. Delete the captures of the site that was being crawled when the problem happened, because some of its visits may have gone out on the wrong network. Visit names on screen start with the `site_id` (for example `jeancoutu_diabetes__reject__r1`). Run `rm -rf outputs/raw/pages/<site_id>_*`. For an interrupted persona journey, run `rm -rf outputs/raw/journeys/<persona>__<state>`.
4. Resume with `python -m t2i crawl --retry-errors`, or `journeys --retry-errors`. The crawl skips visits that already finished. `--retry-errors` also redoes visits that failed while the connection was down; with the VPN firewall on, those end in an error instead of leaking.

**The crawler resumes and skips sites it has already captured.** To recrawl a site — for example after you first crawled it without the VPN connected — delete its captures first and run again. `outputs/raw/` holds only crawl captures (the submission ships nothing there), so clearing it is safe; it does not touch `outputs/results/`, `outputs/release/` or `outputs/processed/`:

```bash
rm -rf outputs/raw          # or, for one site: rm -rf outputs/raw/pages/<site_id>_*
python -m t2i crawl --site <site_id>
```

Live websites change, so a re-crawl will not reproduce the December 2026 numbers exactly; the shipped results and release file are the record of this run.

**Consent recipes.** If a site shows `consent=no_banner` or `no_control` while a banner is visible, copy a CSS selector for the button into `accept_selector` / `reject_selector` in `sites.csv` and recrawl that site. A banner that truly has no Reject button stays `no_control`; that is a finding.

**Manual audit.** Copy `data/manual_audit_template.csv` to `data/manual_audit.csv`; load a page in a Chrome profile with third-party cookies allowed and DevTools > Network open; record every third-party domain, whether it received the page's path or title (`reveals_page`), and whether a persistent identifier came with it (`has_identifier`). `validate` reports the extractor's precision and recall against the audit.

---

## 6. What is deliberately not included, and why

Per the project's ethics plan, raw captures stay private and only hashed data are shared.

| Not included | Why | Shared instead |
|---|---|---|
| `outputs/raw/` (HAR captures, 349 MB) | Contains third-party cookies, tracker IDs and the crawl's exit IP address | `outputs/release/requests_release.csv` |
| `outputs/processed/requests.csv` | The un-hashed request table: raw identifiers and full request URLs | The same table, hashed, in `outputs/release/` |
| `.salt` | The private salt behind the hashes; sharing it would undo them | — |
| `.venv/`, caches, interim working files | Not part of the deliverable | — |

The raw captures can be made available privately upon request. Identifier values in the report's screenshots are blurred except for their first six characters.

All collection used scripted bots on public pages: no accounts, no forms, no booking or patient-portal pages, generic search terms only (Tri-Council Policy Statement, TCPS 2, Art. 2.2). Findings are indicators of potential non-conformity, not legal conclusions.

---

## 7. Code map

| Module | Role |
|---|---|
| `t2i/config.py` | Loads and validates `config.yaml` and the input files |
| `t2i/preflight.py` | The automated pre-run checklist |
| `t2i/consent.py` | Banner detection (10 consent platforms, then English/French button text) and Accept/Reject clicking |
| `t2i/crawl.py` | Page crawl and persona journeys; HAR and POST/beacon capture; resume; politeness; block detection |
| `t2i/extract.py` | Decoding, page matching, identifier rule, tiers |
| `t2i/infer.py` | Classifier, inference attack, what-if protections |
| `t2i/analyze.py` | Tables, framework scoring, hypothesis tests, figures |
| `t2i/tools.py` | Manual-audit validation, kappa, release dataset, CNAME check, training-set builder |
| `t2i/domains.py`, `t2i/trackers_fetch.py` | Registrable domains; tracker and company lists |
| `t2i/__main__.py` | The `python -m t2i …` commands (`python -m t2i --help`) |

---

## 8. Proposal deliverables and where to find them

| Stated in the proposal | Where it is |
|---|---|
| Documented framework (procedure, tier definitions, metrics, framework mapping) | `docs/FRAMEWORK.pdf` |
| The tool: crawler, extractor, persona runner, classifier, pinned dependencies, one-command README | `t2i/`, `requirements.txt`, this README (`python -m t2i all`) |
| Datasets and validation results | `data/`, `outputs/release/`, `outputs/results/validation_*.csv`, `classifier_*.csv` |
| Visualisations of sensitive signals by consent state, and of inference before and after each protection | `outputs/results/figures/` |
| Privacy-by-Design recommendations; final report | The Technical Report |
| Stretch goals | T4 fingerprinting: `outputs/processed/fingerprinting.csv`. Ontario–Quebec comparison: in the report. CNAME-cloaking check: implemented (`python -m t2i cname`) but not run, as it needs live DNS on the crawl network |

---

## 9. Credits and licences

Tracker ownership: DuckDuckGo Tracker Radar (CC BY-NC-SA 4.0). Tracking categories: Disconnect tracking-protection lists (CC BY-NC-SA 4.0). These licences allow non-commercial use with attribution. Software: Python, Playwright (Chromium), pandas, scikit-learn, matplotlib.
