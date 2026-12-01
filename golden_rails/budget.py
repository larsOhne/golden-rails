"""Delay budget: what each source of delay costs, measured by switching it off in the year simulation.

Every scenario runs on the 12 monthly timetables with the same random days as the baseline (common random
numbers). "Off" removes one source completely (the upper bound of any lever on it); "all off" leaves only the
delay that the timetable and the infrastructure create by themselves (none at all if the timetable is
conflict-free). "Half" halves it, a more realistic target for an operational programme.

    python -m golden_rails.budget            # remove-one, all-off and halve-one
"""
from __future__ import annotations

import json
import sys

import numpy as np
import pandas as pd

from .evaluate_year import RES, run_many
from .sim import DAY_FACTOR, DisruptionModel

_dm = DisruptionModel()
SOURCES = {
    "entry": ("Verspätete Abfahrt / Einfahrt ins Netz (Modellzüge)", {"f_entry": 0.0}),
    "background": ("Verspätung der Hintergrundzüge (nur ein Modellknoten)", {"f_bg": 0.0}),
    "dwell": ("Verlängerte Haltezeiten", {"p_dwell": {k: 0.0 for k in _dm.p_dwell}}),
    "corridor": ("Zusatzverspätung je Korridor (Langsamfahrstellen, Baustellen, Unerklärtes)", {"f_seg_pos": 0.0}),
    "approach": ("Zusatzverspätung vor Knoten", {"f_app_pos": 0.0}),
    "running": ("Fahrzeitstreuung", {"run_sd": 0.0}),
    "infra_fault": ("Störungen an Weichen, Signalen, Gleis", {"rate_track_fault": 0.0}),
    "closure": ("Streckensperrungen (Personen, Notarzt, Bäume)", {"rate_full_closure": 0.0}),
    "vehicle": ("Fahrzeugstörungen und -ausfälle", {"f_fail": 0.0}),
    "turnaround": ("Übertragung über Fahrzeugumläufe", {"f_turn": 0.0}),
    "freight": ("Verspätete Güterzüge", {"p_origin": {**_dm.p_origin, "GV": 0.0}}),
}


def _half(ov):
    out = {}
    for k, v in ov.items():
        base = getattr(_dm, k)
        if isinstance(v, dict):
            out[k] = {c: (base[c] * 0.5 if v[c] == 0 and c in base else base[c]) for c in base}
        else:
            out[k] = base * 0.5
    return out


def run(per_month=2, procs=4):
    seed = 130_000
    tasks = [("BASE", "", per_month, seed)]
    allov = {}
    for key, (_, ov) in SOURCES.items():
        tasks.append((f"off:{key}", "", per_month, seed, ov))
        tasks.append((f"half:{key}", "", per_month, seed, _half(ov)))
        for k, v in ov.items():
            if isinstance(v, dict) and k in allov:
                allov[k] = {c: min(allov[k][c], v[c]) for c in v}
            else:
                allov[k] = v
    tasks.append(("off:all", "", per_month, seed, allov))
    res = run_many(tasks, procs, ckpt="budget")
    b = res["BASE"]["runs"]
    bp = np.array([x["pax_delay_min"] for x in b])

    def row(sid):
        r = res[sid]["runs"]
        p = np.array([x["pax_delay_min"] for x in r])
        d = bp - p
        return {"pax_delay_min_day": p.mean(), "saved_day": d.mean(), "se": d.std(ddof=1) / np.sqrt(len(d)),
                "share_of_base": d.mean() / bp.mean(),
                "pax_punct": np.mean([x["pax_punct"] for x in r]), "punct_FV": np.mean([x["punct_FV"] for x in r]),
                "punct_NV": np.mean([x["punct_NV"] for x in r]), "punct_S": np.mean([x["punct_S"] for x in r]),
                "cancel_min_day": np.mean([x["pax_delay_cancel_min"] for x in r])}

    rows = [{"source": "BASE", "name": "heute", **row("BASE")}]
    for key, (name, _) in SOURCES.items():
        rows.append({"source": key, "name": name, "variant": "off", **row(f"off:{key}")})
        rows.append({"source": key, "name": name, "variant": "half", **row(f"half:{key}")})
    rows.append({"source": "all", "name": "alle Quellen aus", "variant": "off", **row("off:all")})
    df = pd.DataFrame(rows)
    base = df.iloc[0]
    df["punct_gain_pp"] = 100 * (df.pax_punct - base.pax_punct)
    df["punct_FV_gain_pp"] = 100 * (df.punct_FV - base.punct_FV)
    df["saved_year_m"] = df.saved_day * DAY_FACTOR / 1e6
    df.to_csv(RES / "delay_budget.csv", index=False)
    pd.set_option("display.width", 250)
    show = df[df.variant.isin(["off", np.nan]) | (df.source == "BASE")].sort_values("saved_day", ascending=False)
    print(show[["source", "name", "saved_day", "se", "share_of_base", "punct_gain_pp", "punct_FV_gain_pp"]]
          .to_string(index=False))
    return df


def _scaled(f, keys=None):
    """All (or the given) sources scaled by factor f."""
    out = {}
    for key, (_, ov) in SOURCES.items():
        if keys and key not in keys:
            continue
        for k, v in ov.items():
            base = getattr(_dm, k)
            if isinstance(v, dict):
                cur = out.get(k, dict(base))
                out[k] = {c: (base[c] * f if v[c] == 0 and c in base else cur[c]) for c in base}
            else:
                out[k] = base * f
    return out


PORTFOLIO = None


def scaled(per_month=2, procs=4):
    """Punctuality when every source is reduced by the same factor, without and with the greedy portfolio."""
    seed = 130_000
    port = pd.read_csv(RES / "year_portfolio.csv")
    cand = pd.read_csv(RES / "year_candidates.csv").set_index("id")
    ch = ";".join(cand.loc[i, "changes"] for i in port.id.dropna() if i in cand.index)
    tasks = [("BASE", "", per_month, seed)]
    for f in (0.75, 0.5, 0.3, 0.2, 0.1, 0.05):
        tasks.append((f"all:{f}", "", per_month, seed, _scaled(f)))
        tasks.append((f"all:{f}+P", ch, per_month, seed, _scaled(f)))
    tasks.append(("P", ch, per_month, seed))
    res = run_many(tasks, procs, ckpt="budget")
    rows = []
    for t in tasks:
        r = res[t[0]]["runs"]
        rows.append({"id": t[0], "pax_delay_min_day": np.mean([x["pax_delay_min"] for x in r]),
                     "pax_punct": np.mean([x["pax_punct"] for x in r]), "punct_FV": np.mean([x["punct_FV"] for x in r]),
                     "punct_NV": np.mean([x["punct_NV"] for x in r]), "punct_S": np.mean([x["punct_S"] for x in r])})
    df = pd.DataFrame(rows)
    df.to_csv(RES / "delay_budget_scaled.csv", index=False)
    print(df.round(3).to_string(index=False))
    return df


if __name__ == "__main__":
    if sys.argv[1:2] == ["scaled"]:
        scaled()
    else:
        run(*(int(a) for a in sys.argv[1:]))
