"""What replacing old signalling (relay / mechanical interlockings) achieves in the year simulation.

Scenarios on the 12 monthly timetables (common random numbers):
  BASE      today, corridor fault rates by signalling generation (network.load_fault_rates)
  LST-ALL   every corridor with electronic interlocking (upper bound of the replacement programme)
  NO-FAULT  no infrastructure faults at all (one track blocked), full closures (persons, trees) kept
then the corridors one by one (``corridors``) for the ranking by passenger minutes per euro.

    python -m golden_rails.lst_eval bound
    python -m golden_rails.lst_eval corridors
"""
from __future__ import annotations

import json
import sys

import numpy as np
import pandas as pd

from . import measures as M
from .evaluate_year import RES, run_many, summarise
from .network import load_network, segment_name
from .sim import DAY_FACTOR, DisruptionModel

LST_MEUR_TKM = 0.8          # electronic / digital interlocking per track-km of replaced signalling (0.5-1.5)
LST_LIFE = 25


def _summ(res, base="BASE"):
    b = res[base]["runs"]
    out = {}
    for k, r in res.items():
        out[k] = {"pax_delay_min_day": float(np.mean([x["pax_delay_min"] for x in r["runs"]])),
                  "saved_day": float(np.mean([y["pax_delay_min"] - x["pax_delay_min"] for x, y in zip(r["runs"], b)])),
                  "pax_punct": float(np.mean([x["pax_punct"] for x in r["runs"]])),
                  "punct_FV": float(np.mean([x["punct_FV"] for x in r["runs"]]))}
    return out


def bound(per_month=4):
    net = load_network()
    old = [s.id for s in net.segments.values() if s.fault_mult > net.fault_new + 1e-9]
    allch = ";".join(f"lst:{s}" for s in old)
    res = run_many([("BASE", "", per_month, 110_000), ("LST-ALL", allch, per_month, 110_000)], ckpt="lst")
    nof = run_many([("NO-FAULT", "", per_month, 110_000)], dm=DisruptionModel(rate_track_fault=0.0), ckpt="lst_nofault")
    res.update(nof)
    out = _summ(res)
    tkm = sum(net.segments[s].length * net.segments[s].tracks for s in old)
    out["LST-ALL"]["track_km"] = tkm
    out["LST-ALL"]["capex_meur"] = tkm * LST_MEUR_TKM
    (RES / "lst_bound.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


def fleet_bound(per_month=4):
    """Fleet renewal: all units older than 15 years replaced (per group and all), and no vehicle failures."""
    from . import fleet
    from .sim import build_trains, month_timetable
    net = load_network()
    tt, bg = month_timetable("2026-05")
    net.bg_file = str(bg)
    sizes = fleet.fleet_sizes(build_trains(net, tt_file=tt))
    groups = [g for g, (sh, _) in net.fleet_old.items() if sh > 0 and g in sizes]
    tasks = [("BASE", "", per_month, 120_000), ("RENEW-ALL", ";".join(f"renew:{g}" for g in groups), per_month, 120_000)]
    tasks += [(f"RENEW-{g}", f"renew:{g}", per_month, 120_000) for g in groups]
    res = run_many(tasks, ckpt="fleet")
    res.update(run_many([("NO-VEH-FAIL", "", per_month, 120_000)], dm=DisruptionModel(f_fail=0.0),
                        ckpt="fleet_nofail"))
    out = _summ(res)
    for g in groups:
        sh = net.fleet_old[g][0]
        n = sizes[g] * sh
        price = M.vehicle_price(g)
        out[f"RENEW-{g}"].update({"vehicles": n, "capex_meur": n * price,
                                  "annual_cost_meur": n * price * M.annuity(M.LIFE["vehicle"])})
    (RES / "fleet_bound.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


def catalogue():
    net = load_network()
    tech = pd.read_csv(M.DATA / "segment_technology.csv").set_index("segment")
    rows = []
    for s in net.segments.values():
        if s.fault_mult <= net.fault_new + 1e-9:
            continue
        old = float(tech.loc[s.id, "sh_relay"] + tech.loc[s.id, "sh_mechanical"]) if s.id in tech.index else 1.0
        tkm = s.length * s.tracks * old
        capex = tkm * LST_MEUR_TKM
        rows.append({"id": f"LST-{s.id}", "option": "LST", "name": f"Stellwerkserneuerung {segment_name(net, s.id)}",
                     "changes": f"lst:{s.id}", "capex_meur": capex,
                     "annual_cost_meur": capex * M.annuity(LST_LIFE), "segment": s.id, "old_share": old,
                     "fault_mult": s.fault_mult, "kind": "measure"})
    return pd.DataFrame(rows)


def corridors(per_month=4):
    cat = catalogue()
    tasks = [("BASE", "", per_month, 110_000)] + [(c.id, c.changes, per_month, 110_000) for c in cat.itertuples()]
    res = run_many(tasks, ckpt="lst_corr")
    out = summarise(cat, res)
    out.to_csv(RES / "lst_corridors.csv", index=False)
    print(out[["id", "name", "capex_meur", "pax_min_saved_per_day", "se_per_day", "kpi_paxmin_per_keur"]]
          .head(25).to_string(index=False))


if __name__ == "__main__":
    {"bound": bound, "corridors": corridors, "fleet": fleet_bound}[sys.argv[1]]()
