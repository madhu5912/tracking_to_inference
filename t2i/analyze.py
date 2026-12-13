"""Analysis: tier tables, per-site framework scores, hypothesis summary, figures.

Consent-state view used for the page crawl (important when reading every table):
    none    -> every request (the visitor never touched the banner)
    reject  -> only requests sent AFTER clicking Reject, on visits where the click succeeded
    accept  -> only requests sent AFTER clicking Accept, on visits where the click succeeded
Requests sent before a click are the same situation as "none" and are not double counted.
"""
from __future__ import annotations

from itertools import combinations
from pathlib import Path

import matplotlib

matplotlib.use("Agg")                                    # no display needed
import matplotlib.pyplot as plt
import matplotlib.ticker
import pandas as pd
from scipy import stats

from .config import CONTROL, Config

# Reference categorical palette (colour-blind-checked order); colour follows the state, never its rank.
STATE_COLOR = {"none": "#2a78d6", "reject": "#eb6834", "accept": "#1baf7a"}
INK, MUTED, GRID = "#0b0b0b", "#898781", "#e1e0d9"
SCORE = {0: "pass", 1: "partial", 2: "fail"}


def state_view(req: pd.DataFrame) -> pd.DataFrame:
    """Rows of the page crawl that count for each consent state (see module docstring)."""
    p = req[req["kind"] == "page"]
    keep = (p["state"] == "none") | ((p["consent_status"] == "clicked") & (p["phase"] == "post"))
    return p[keep]


def _worst(tiers: pd.Series) -> int:
    """0 = no page-revealing request, 1 = T2 at worst, 2 = T3 present."""
    return 2 if (tiers == "T3").any() else 1 if (tiers == "T2").any() else 0


def page_state_table(cfg: Config, req: pd.DataFrame, visits: pd.DataFrame) -> pd.DataFrame:
    """Per page and consent state: median counts across repeats."""
    sv = state_view(req)
    per_visit = (sv.groupby(["page_id", "state", "visit_id"])
                 .agg(n_third_party=("req_site", "size"),
                      n_t2=("tier", lambda s: (s == "T2").sum()), n_t3=("tier", lambda s: (s == "T3").sum()),
                      entities_page_revealing=("entity", lambda s: s[sv.loc[s.index, "page_revealing"]].nunique()))
                 .reset_index())
    # Visits that sent no third-party request at all must count as zeros, not vanish.
    ok = visits[(visits["kind"] == "page") & (visits["status"] == "ok")
                & ((visits["state"] == "none") | (visits["consent_status"] == "clicked"))]
    per_visit = ok[["page_id", "state", "visit_id"]].merge(per_visit, how="left").fillna(0)
    out = per_visit.groupby(["page_id", "state"]).median(numeric_only=True).reset_index()
    pages, sites = cfg.pages(), cfg.sites()
    out["site_id"] = out["page_id"].map(lambda p: pages[p].site_id)
    out["category"] = out["page_id"].map(lambda p: pages[p].category)
    out["site_group"] = out["site_id"].map(lambda s: sites[s].group)
    out["worst_tier"] = [("T3" if r.n_t3 > 0 else "T2" if r.n_t2 > 0 else "T1-or-none") for r in out.itertuples()]
    return out


def site_scores(cfg: Config, req: pd.DataFrame, visits: pd.DataFrame) -> pd.DataFrame:
    """Per site: NIST privacy-engineering objectives and the legal benchmark for its type.

    Scores use sensitive-category pages only. Each is an INDICATOR for discussion, not a legal finding.
      predictability   would a visitor expect this? -> page-revealing data sent before any choice
      manageability    can the visitor stop it?     -> page-revealing data still sent after Reject
                                                       (fail when tracking exists but no Reject is offered)
      disassociability can it work without linking to a person? -> page data sent with a persistent ID
                       when the visitor has not accepted (no interaction, or after Reject)
    """
    sv = state_view(req)
    sens = sv[sv["category"] != CONTROL]
    rows = []
    v_ok = visits[(visits["kind"] == "page") & (visits["status"] == "ok")]
    for sid, site in cfg.sites().items():
        v = v_ok[v_ok["site_id"] == sid]
        if v.empty:
            rows.append({"site_id": sid, "group": site.group, "province": site.province, "crawled": False})
            continue
        s = sens[sens["site_id"] == sid]
        none, rej, acc = (s[s["state"] == st] for st in ("none", "reject", "accept"))
        banner = v["banner"].replace("", pd.NA).dropna()
        reject_clicked = ((v["state"] == "reject") & (v["consent_status"] == "clicked")).any()
        reject_missing = ((v["state"] == "reject") & (v["consent_status"] == "no_control")).any()
        pre = _worst(none["tier"])
        if reject_clicked:
            manage = _worst(rej["tier"])
        else:                                   # no working Reject: fail if there is anything to reject
            manage = 2 if pre > 0 else 0
        everything = pd.concat([none, rej, acc])
        # Linking after an explicit Accept is the visitor's choice, so it is not counted against the site.
        disassoc = _worst(pd.concat([none, rej])["tier"])
        legal, flags = _legal(site, pre, manage, bool(len(banner)))
        rows.append({
            "site_id": sid, "group": site.group, "province": site.province, "crawled": True,
            "banner": banner.iloc[0] if len(banner) else "none",
            "reject_offered": bool(reject_clicked) if (reject_clicked or reject_missing or len(banner)) else False,
            "pre_choice_worst_tier": ["none", "T2", "T3"][pre],
            "after_reject_worst_tier": ["none", "T2", "T3"][_worst(rej["tier"])] if reject_clicked else "n/a",
            "after_accept_worst_tier": ["none", "T2", "T3"][_worst(acc["tier"])] if len(acc) else "n/a",
            "entities_receiving_sensitive_pages": everything[everything["page_revealing"]]["entity"].nunique(),
            "predictability": SCORE[pre], "manageability": SCORE[manage], "disassociability": SCORE[disassoc],
            "legal_benchmark": legal, "indicators": "; ".join(flags) or "none observed",
        })
    return pd.DataFrame(rows)


def _legal(site, pre: int, manage: int, has_banner: bool) -> tuple[str, list[str]]:
    """Which law is the yardstick for this site type, and which indicators were observed."""
    flags = []
    if site.group == "commercial":
        law = "PIPEDA (OPC behavioural-advertising guidance)"
        if pre:
            flags.append("sensitive page data sent to third parties without opt-in (OPC: opt-out unsuitable "
                         "for sensitive information)")
        if manage == 2:
            flags.append("page data with identifier continues after Reject, or no Reject offered")
        if site.province == "QC":
            law += " + Quebec Law 25 s. 8.1"
            if pre == 2:
                flags.append("identifying/profiling technology active by default (Law 25 s. 8.1)")
    elif site.group == "hospital":
        law = "Ontario FIPPA + PHIPA" if site.province == "ON" else "provincial public-sector/health privacy law"
        if pre:
            flags.append("page-level health-topic data reaches third parties; whether this is personal health "
                         "information under PHIPA is an open question")
        if pre and not has_banner:
            flags.append("no notice or choice offered")
    else:
        law = "none applied (charity: generally outside PIPEDA); NIST objectives and good practice only"
        if pre:
            flags.append("good practice: sensitive page data sent to third parties by default")
    return law, flags


def exposure_graph(req: pd.DataFrame) -> pd.DataFrame:
    """Which company received which category of sensitive signal, at which tier, in which state."""
    sv = state_view(req)
    sv = sv[sv["page_revealing"] & (sv["category"] != CONTROL)]
    if sv.empty:
        return pd.DataFrame(columns=["entity", "category", "state", "tier", "n_sites", "n_pages", "known_tracker"])
    return (sv.groupby(["entity", "category", "state", "tier"])
            .agg(n_sites=("site_id", "nunique"), n_pages=("page_id", "nunique"),
                 known_tracker=("known_tracker", "max")).reset_index()
            .sort_values(["n_sites", "entity"], ascending=[False, True]))


def stability(req: pd.DataFrame) -> pd.DataFrame:
    """Run-to-run stability: Jaccard overlap of page-revealing third-party domains between repeats."""
    sv = state_view(req)
    rows = []
    for (page, state), g in sv[sv["page_revealing"]].groupby(["page_id", "state"]):
        sets = [set(v["req_site"]) for _, v in g.groupby("visit_id")]
        pairs = [len(a & b) / len(a | b) for a, b in combinations(sets, 2) if a | b]
        if pairs:
            rows.append({"page_id": page, "state": state, "repeats": len(sets),
                         "mean_jaccard": round(sum(pairs) / len(pairs), 3)})
    return pd.DataFrame(rows, columns=["page_id", "state", "repeats", "mean_jaccard"])


def hypotheses(cfg: Config, pst: pd.DataFrame, inf_summary: pd.DataFrame) -> str:
    """Plain-language summary of H1-H4 with the numbers behind each. Written to summary.md."""
    L = ["# Results summary", "",
         "_Generated by `python -m t2i analyze`. Numbers describe the sampled pages only; "
         "indicators are not legal conclusions._", ""]
    sens = pst[pst["category"] != CONTROL]
    none = sens[sens["state"] == "none"]
    n = len(none)
    if n:
        t3, t2p = (none["n_t3"] > 0).sum(), ((none["n_t2"] > 0) | (none["n_t3"] > 0)).sum()
        L += ["## H1 - sensitive pages send page-revealing data before any choice",
              f"- Sensitive pages crawled with no interaction: **{n}**",
              f"- Sent page-revealing data to a third party (T2 or T3): **{t2p}** ({t2p / n:.0%})",
              f"- Sent it together with a persistent identifier (T3): **{t3}** ({t3 / n:.0%})", ""]
    wide = sens.assign(pr=sens["n_t2"] + sens["n_t3"]).pivot(index="page_id", columns="state", values="pr")
    if {"none", "reject"} <= set(wide.columns):
        both = wide[["none", "reject"]].dropna()
        L += ["## H3 (page level) - does Reject stop page-revealing requests?",
              f"- Pages where Reject could be clicked: **{len(both)}**"]
        if len(both):
            still = (both["reject"] > 0).sum()
            L.append(f"- Still sent page-revealing data after Reject: **{still}** ({still / len(both):.0%})")
            diff = both["none"] - both["reject"]
            if len(both) >= 6 and (diff != 0).any():
                w = stats.wilcoxon(both["none"], both["reject"])
                L.append(f"- Paired Wilcoxon, no-interaction vs after-Reject counts: W={w.statistic:.1f}, "
                         f"p={w.pvalue:.4f} (n={len(both)})")
            else:
                L.append("- Too few pages (or no differences) for a Wilcoxon test; report counts only.")
        L.append("")
    if len(inf_summary):
        def cell(state, scope, prot, col):
            r = inf_summary[(inf_summary.state == state) & (inf_summary.scope == scope)
                            & (inf_summary.protection == prot)]
            return r[col].iloc[0] if len(r) else None
        L += ["## H2 - inference from tracker-received data alone (no interaction)",
              f"- Precision: **{cell('none', 'all', 'baseline', 'precision')}**, any-tracker recall: "
              f"**{cell('none', 'all', 'baseline', 'any_tracker_recall')}**, companies able to infer at least "
              f"one true interest: **{cell('none', 'all', 'baseline', 'inference_reach')}**", "",
              "## H3 (inference) - after choosing Reject",
              f"- Whole journey (includes what leaked before the click): recall "
              f"**{cell('reject', 'all', 'baseline', 'any_tracker_recall')}**, reach "
              f"**{cell('reject', 'all', 'baseline', 'inference_reach')}**",
              f"- Only traffic sent after the Reject click: recall "
              f"**{cell('reject', 'post_choice', 'baseline', 'any_tracker_recall')}**, reach "
              f"**{cell('reject', 'post_choice', 'baseline', 'inference_reach')}**", "",
              "## H4 - what-if protections (no-interaction journeys; honour_reject on Reject journeys)", "",
              "| Protection | Any-tracker recall | Inference reach | Precision |", "|---|---|---|---|"]
        for prot in ["baseline", "strip_paths", "strip_titles_events", "domain_only"]:
            L.append(f"| {prot} | {cell('none', 'all', prot, 'any_tracker_recall')} | "
                     f"{cell('none', 'all', prot, 'inference_reach')} | {cell('none', 'all', prot, 'precision')} |")
        L.append(f"| honour_reject (Reject journeys) | {cell('reject', 'all', 'honour_reject', 'any_tracker_recall')} | "
                 f"{cell('reject', 'all', 'honour_reject', 'inference_reach')} | "
                 f"{cell('reject', 'all', 'honour_reject', 'precision')} |")
        L.append("")
    return "\n".join(L)


# -------------------------------------------------------------------- figures
def _style(ax, title: str, ylabel: str):
    ax.set_title(title, loc="left", fontsize=11, color=INK, pad=10)
    ax.set_ylabel(ylabel, color=MUTED, fontsize=9)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#c3c2b7")
    ax.tick_params(colors=MUTED, labelsize=9, length=0)


def _grouped(ax, table: pd.DataFrame, states: list[str], fmt="{:.0%}", n: dict | None = None):
    """Grouped bars: x groups = table index, one bar per consent state, value labels on top.
    n: optional {state: sample size}, shown in the legend so small groups are visible."""
    width = 0.8 / max(len(states), 1)
    for i, st in enumerate(states):
        if st not in table.columns:
            continue
        xs = [x + i * width for x in range(len(table))]
        bars = ax.bar(xs, table[st].fillna(0), width=width * 0.92, color=STATE_COLOR.get(st, MUTED),
                      label=f"{st} (n={n[st]})" if n and st in n else st)
        for b, v in zip(bars, table[st]):
            if pd.notna(v):
                ax.text(b.get_x() + b.get_width() / 2, b.get_height(), fmt.format(v), ha="center", va="bottom",
                        fontsize=8, color=INK)
    ax.set_xticks([x + width * (len(states) - 1) / 2 for x in range(len(table))], table.index)
    # Legend sits under the plot so it can never collide with the title.
    ax.legend(frameon=False, fontsize=9, title="consent state", title_fontsize=9, loc="upper center",
              bbox_to_anchor=(0.5, -0.1), ncols=len(states))


def recipients(req: pd.DataFrame) -> pd.Series:
    """Number of distinct sites on which each company received sensitive-page data (no interaction)."""
    sv = state_view(req)
    sv = sv[sv["page_revealing"] & (sv["category"] != CONTROL) & (sv["state"] == "none")]
    return sv.groupby("entity")["site_id"].nunique().sort_values()


def figures(cfg: Config, pst: pd.DataFrame, top_recipients: pd.Series, inf_summary: pd.DataFrame, out: Path) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    made, states = [], list(cfg.crawl["consent_states"])
    sens = pst[pst["category"] != CONTROL]

    if len(sens):   # Fig 1: share of sensitive pages reaching T2 / T3, by consent state
        t = pd.DataFrame({st: {"page data sent (T2 or T3)": ((g.n_t2 > 0) | (g.n_t3 > 0)).mean(),
                               "with persistent ID (T3)": (g.n_t3 > 0).mean()}
                          for st, g in sens.groupby("state")})
        n_pages = {st: int(len(g)) for st, g in sens.groupby("state")}
        fig, ax = plt.subplots(figsize=(7, 4))
        _grouped(ax, t, states, n=n_pages)
        ax.set_ylim(0, 1.12)
        ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
        _style(ax, "Share of sensitive pages that reveal the page to a third party", "share of pages")
        ax.annotate("n = sensitive pages where that state could be carried out", xy=(0, -0.3),
                    xycoords="axes fraction", fontsize=7, color=MUTED)
        made.append(out / "fig1_tiers_by_state.png")
        fig.savefig(made[-1], dpi=200, bbox_inches="tight"); plt.close(fig)

    if len(top_recipients):     # Fig 2: which companies see sensitive pages on the most sites (no interaction)
        top = top_recipients.tail(12)
        fig, ax = plt.subplots(figsize=(7, 0.36 * len(top) + 1.4))
        bars = ax.barh(top.index, top.values, color=STATE_COLOR["none"], height=0.62)
        ax.bar_label(bars, padding=3, fontsize=8, color=INK)
        _style(ax, "Companies receiving sensitive-page data, by number of sites (no interaction)", "")
        ax.set_xlabel("sites", color=MUTED, fontsize=9)
        ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
        ax.grid(axis="y", visible=False); ax.grid(axis="x", color=GRID, linewidth=0.8)
        made.append(out / "fig2_top_recipients.png")
        fig.savefig(made[-1], dpi=200, bbox_inches="tight"); plt.close(fig)

    if len(inf_summary):
        base = inf_summary[inf_summary["protection"] == "baseline"]
        t = base.pivot(index="scope", columns="state", values="any_tracker_recall").reindex(["all", "post_choice"])
        t.index = ["whole journey", "after the choice only"]
        fig, ax = plt.subplots(figsize=(7, 4))  # Fig 3: inference recall by consent state
        _grouped(ax, t.astype(float), states)
        ax.set_ylim(0, 1.12)
        ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
        _style(ax, "Share of personas' sensitive interests inferred by at least one company", "any-tracker recall")
        made.append(out / "fig3_inference_by_state.png")
        fig.savefig(made[-1], dpi=200, bbox_inches="tight"); plt.close(fig)

        w = inf_summary[(inf_summary["state"] == "none") & (inf_summary["scope"] == "all")
                        & (inf_summary["protection"] != "honour_reject")].set_index("protection")
        hr = inf_summary[(inf_summary["state"] == "reject") & (inf_summary["scope"] == "all")
                         & (inf_summary["protection"].isin(["baseline", "honour_reject"]))].set_index("protection")
        labels = ["no protection", "strip paths", "strip titles\n& events", "domain only"]
        keys = ["baseline", "strip_paths", "strip_titles_events", "domain_only"]
        reach = [w["inference_reach"].get(k) for k in keys]
        recall = [w["any_tracker_recall"].get(k) for k in keys]
        if len(hr) == 2:
            labels += ["Reject as\nobserved", "Reject fully\nhonoured"]
            reach += [hr["inference_reach"].get("baseline"), hr["inference_reach"].get("honour_reject")]
            recall += [hr["any_tracker_recall"].get("baseline"), hr["any_tracker_recall"].get("honour_reject")]
        num = lambda v: float(v) if v is not None and pd.notna(v) else 0.0
        reach, recall = [num(v) for v in reach], [num(v) for v in recall]
        fig, ax = plt.subplots(figsize=(7.6, 4))  # Fig 4: what each protection leaves inferable
        colors = [STATE_COLOR["none"]] * 4 + [STATE_COLOR["reject"]] * (len(reach) - 4)
        bars = ax.bar(labels, reach, color=colors, width=0.62)
        ax.bar_label(bars, labels=[f"{int(v)}\n(recall {r:.0%})" for v, r in zip(reach, recall)],
                     padding=2, fontsize=8, color=INK)
        ax.set_ylim(0, max(reach + [1]) * 1.3)
        ax.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
        _style(ax, "Companies still able to infer a sensitive interest (blue: no interaction, orange: Reject)",
               "companies (inference reach)")
        made.append(out / "fig4_whatif.png")
        fig.savefig(made[-1], dpi=200, bbox_inches="tight"); plt.close(fig)
    return made
