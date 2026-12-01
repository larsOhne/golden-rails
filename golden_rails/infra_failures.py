"""Infrastructure failure rate by signalling technology, estimated from DB delay data and OSM.

1. Incidents (``events``): the DB data have no delay causes. An infrastructure incident shows up as several
   different trains losing time on the same stretch between two consecutive stations at the same time.
   An *incident hour* on a stretch (both directions pooled) is an hour in which at least ``MIN_TRAINS`` different
   trains gain at least ``MIN_GAIN`` minutes between the two stations; consecutive incident hours form one
   incident. Single late trains (vehicle faults, dwell) do not count.
2. Technology (``legs``): each stretch is routed on the OSM network; the main signals on the route give the
   share of mechanical (semaphore), relay (Hp/Sv light signals) and electronic (Ks, ETCS) signalling.
3. Rate ratio (``fit``): Poisson / negative-binomial regression of incidents per stretch with exposure
   (days observed), controlling for traffic (trains per day), length, train mix, line speed and electrification.
   exp(coefficient of the mechanical share) = incident rate of an all-mechanical stretch relative to an
   all-electronic one with otherwise equal characteristics.

    python -m golden_rails.infra_failures events     # incidents per month (~2 min per month)
    python -m golden_rails.infra_failures legs       # OSM routing and technology shares of the stretches
    python -m golden_rails.infra_failures fit
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .data_delays import category
from .observed_agg import YEAR

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
OUT = ROOT / "data" / "infra_failures"
RES = ROOT / "results"
MIN_GAIN = 5.0          # min lost between two consecutive stations
MIN_TRAINS = 2          # different trains in the same hour
MIN_DAY_TRAINS = 8
VEH_GAIN = 10.0         # min lost by a single train on a stretch: vehicle-like event      # stretches with fewer trains per day are dropped (no detection power)


def _load(month):
    cols = ["station_name", "eva", "train_type", "train_number", "train_line_station_num", "id", "line_number",
            "arrival_planned_time", "arrival_change_time", "departure_planned_time", "departure_change_time",
            "arrival_is_canceled", "departure_is_canceled", "is_replacement_train", "is_additional_stop"]
    df = pq.read_table(RAW / "delays" / f"data-{month}.parquet", columns=cols).to_pandas()
    df = df[~df.is_replacement_train.fillna(False) & ~df.is_additional_stop.fillna(False)]
    df["cat"] = category(df.train_type)
    df = df[df.cat != "DROP"]
    df["trip"] = df["id"].str.rsplit("-", n=1).str[0].astype("category").cat.codes
    df["train"] = (df.train_type + df.train_number.astype(str)).astype("category").cat.codes
    df["line"] = (df.train_type.astype(str) + " " + df.line_number.fillna("").astype(str)).str.strip()
    df = df.drop(columns=["id", "train_number", "line_number", "is_replacement_train", "is_additional_stop"])
    for c in ("station_name", "eva", "cat", "train_type", "line"):
        df[c] = df[c].astype("category")
    df["arr_delay"] = (df.arrival_change_time.fillna(df.arrival_planned_time)
                       - df.arrival_planned_time).dt.total_seconds() / 60
    df["dep_delay"] = (df.departure_change_time.fillna(df.departure_planned_time)
                       - df.departure_planned_time).dt.total_seconds() / 60
    df.loc[df.arrival_is_canceled.fillna(False), "arr_delay"] = np.nan
    df.loc[df.departure_is_canceled.fillna(False), "dep_delay"] = np.nan
    df = df.sort_values(["trip", "train_line_station_num"])
    # line identity: product/line plus the end stations of the run (S1 exists in many cities, ICE has no line)
    g = df.groupby("trip", sort=False).station_name
    ends = pd.DataFrame({"f": g.first().astype(str), "l": g.last().astype(str)})
    pair = np.where(ends.f < ends.l, ends.f + " – " + ends.l, ends.l + " – " + ends.f)
    lk = pd.Series(pair, index=ends.index)
    df["line"] = (df.line.astype(str) + " | " + df.trip.map(lk)).astype("category")
    return df


def trips_of_month(df):
    """Per line: trips, fully cancelled trips and trips cancelled on the way (tail of the run cancelled)."""
    canc = (df.arrival_is_canceled.fillna(False) | df.departure_is_canceled.fillna(False)).values
    d = pd.DataFrame({"trip": df.trip.values, "line": df.line.values, "cat": df.cat.values, "canc": canc,
                      "dep": df.departure_planned_time.values, "arr": df.arrival_planned_time.values,
                      "st": df.station_name.astype(str).values})
    g = d.groupby("trip", sort=False)
    mono = (g.canc.cummax() == d.canc)
    t = pd.DataFrame({"line": g.line.first(), "cat": g.cat.first(), "stops": g.size(),
                      "first_c": g.canc.first(), "last_c": g.canc.last(), "all_c": g.canc.all(),
                      "mono": mono.groupby(d.trip, sort=False).all(),
                      "dur": (g.arr.max() - g.dep.min()).dt.total_seconds() / 60})
    t["tail_cancel"] = ~t.first_c & t.last_c & t.mono & ~t.all_c
    t["full_cancel"] = t.all_c
    # where a tail-cancelled run was cut: last served stop -> first cancelled stop
    same = np.r_[False, d.trip.values[1:] == d.trip.values[:-1]]
    prev_c = np.r_[False, d.canc.values[:-1]]
    cut = same & d.canc.values & ~prev_c
    ic = np.flatnonzero(cut)
    cuts = pd.DataFrame({"trip": d.trip.values[ic], "a": d.st.values[ic - 1], "b": d.st.values[ic],
                         "t": d.dep.values[ic - 1]})
    cuts = cuts[cuts.trip.isin(t.index[t.tail_cancel])].drop_duplicates("trip")
    cuts["key"] = np.where(cuts.a < cuts.b, cuts.a + "|" + cuts.b, cuts.b + "|" + cuts.a)
    cuts["hour"] = pd.to_datetime(cuts.t).dt.floor("h")
    cuts = cuts.join(t[["line", "cat"]], on="trip")
    agg = t.groupby(["line", "cat"], observed=True).agg(
        trips=("stops", "size"), stops=("stops", "sum"), trip_min=("dur", "sum"),
        full_cancel=("full_cancel", "sum"), tail_cancel=("tail_cancel", "sum")).reset_index()
    return agg, cuts


def legs_of_month(month, trip_stats=None):
    """One row per train and stretch between two consecutive stops."""
    df = _load(month)
    if trip_stats is not None:
        trip_stats.append(trips_of_month(df))
    df = df.drop(columns=["arrival_change_time", "departure_change_time", "arrival_is_canceled",
                          "departure_is_canceled", "train_type"])
    same = df.trip.values[1:] == df.trip.values[:-1]
    ia = np.flatnonzero(same)
    a, b = df.iloc[ia], df.iloc[ia + 1]
    ok = (a.departure_planned_time.notna().values & b.arrival_planned_time.notna().values)
    a, b = a[ok], b[ok]
    run = pd.Series(b.arrival_planned_time.values - a.departure_planned_time.values).dt.total_seconds() / 60
    leg = pd.DataFrame({
        "a": a.station_name.astype(str).values, "b": b.station_name.astype(str).values,
        "eva_a": a.eva.astype(str).values, "eva_b": b.eva.astype(str).values,
        "train": a.train.values, "cat": a.cat.astype(str).values, "line": a.line.astype(str).values,
        "t": a.departure_planned_time.values, "run_min": run.values,
        "gain": b.arr_delay.values - a.dep_delay.values})
    del df, a, b
    leg = leg[(leg.run_min > 0) & (leg.run_min < 60)]
    leg["key"] = np.where(leg.a < leg.b, leg.a + "|" + leg.b, leg.b + "|" + leg.a)
    leg["key"] = leg.key.astype("category")
    return leg


def events_of_month(month):
    ts = []
    leg = legs_of_month(month, ts)
    leg["line"] = leg.line.astype("category")
    leg["day"] = leg.t.dt.normalize()
    leg["hour"] = leg.t.dt.floor("h")
    # exposure and characteristics per stretch
    expo = leg.groupby("key", observed=True).agg(trains=("train", "size"), days=("day", "nunique"),
                                  share_FV=("cat", lambda c: (c == "FV").mean()),
                                  share_S=("cat", lambda c: (c == "S").mean()),
                                  run_min=("run_min", "median"),
                                  eva_a=("eva_a", "first"), eva_b=("eva_b", "first"),
                                  a=("a", "first"), b=("b", "first"))
    hit = leg[leg.gain >= MIN_GAIN]
    h = hit.groupby(["key", "hour"], observed=True).agg(n=("train", "nunique"), gain=("gain", "sum"),
                                                                      gmax=("gain", "max")).reset_index()
    h = h[h.n >= MIN_TRAINS].copy()
    h["key"] = h.key.astype(str)
    h = h.sort_values(["key", "hour"])
    # consecutive incident hours -> one incident
    new = (h.key != h.key.shift()) | ((h.hour - h.hour.shift()) > pd.Timedelta("1h"))
    h["event"] = new.cumsum()
    ev = h.groupby("event").agg(key=("key", "first"), start=("hour", "first"), hours=("hour", "size"),
                                trains=("n", "sum"), nmax=("n", "max"), delay_min=("gain", "sum"),
                                gain_max=("gmax", "max")).reset_index(drop=True)
    ev["month"] = month
    expo["month"] = month
    # vehicle-like events: one train loses >= VEH_GAIN min on a stretch while no other train on that stretch
    # loses >= MIN_GAIN min in the same hour (the stretch itself was fine)
    cnt = hit.groupby(["key", "hour"], observed=True).train.nunique().rename("n_hit")
    v = leg[leg.gain >= VEH_GAIN].join(cnt, on=["key", "hour"])
    v = v[v.n_hit == 1]
    lines = leg.groupby(["line", "cat"], observed=True).agg(legs=("gain", "size"), run_min=("run_min", "sum"),
                                                            legs_obs=("gain", "count")).reset_index()
    vv = v.groupby(["line", "cat"], observed=True).agg(veh_events=("gain", "size"),
                                                       veh_delay=("gain", "sum")).reset_index()
    agg, cuts = ts[0]
    # tail cancellations at a stretch with an infrastructure incident in that hour (or the hour before) are
    # attributed to the infrastructure, the rest to the vehicle (or staff)
    inc = set(zip(h.key, h.hour)) | set(zip(h.key, h.hour + pd.Timedelta("1h")))
    cuts["infra"] = [(k, hr) in inc for k, hr in zip(cuts.key, cuts.hour)]
    ci = cuts.groupby(["line", "cat"], observed=True).infra.sum().rename("tail_infra").reset_index()
    agg = agg.merge(ci, on=["line", "cat"], how="left").fillna({"tail_infra": 0})
    agg["tail_clean"] = agg.tail_cancel - agg.tail_infra
    lines = lines.merge(vv, on=["line", "cat"], how="left").merge(agg, on=["line", "cat"], how="left")
    lines = lines.fillna({"veh_events": 0, "veh_delay": 0})
    lines["month"] = month
    lines["line"] = lines.line.astype(str)
    return ev, expo.reset_index(), lines


def events():
    OUT.mkdir(parents=True, exist_ok=True)
    for m in YEAR:
        f = OUT / f"events_{m}.parquet"
        if (OUT / f"lines_{m}.parquet").exists():
            continue
        ev, expo, lines = events_of_month(m)
        lines.to_parquet(OUT / f"lines_{m}.parquet", index=False)
        ev.to_parquet(f, index=False)
        expo.to_parquet(OUT / f"exposure_{m}.parquet", index=False)
        print(f"{m}: {len(ev)} incidents on {expo.key.nunique()} stretches", flush=True)


# ------------------------------------------------------------------ OSM technology per stretch
def _station_coords():
    st = pd.read_parquet(RAW / "osm" / "stations_de.parquet")
    by_uic = st.dropna(subset=["uic_ref"]).drop_duplicates("uic_ref").set_index("uic_ref")[["lat", "lon"]]
    by_name = st.drop_duplicates("name").set_index("name")[["lat", "lon"]]
    return by_uic, by_name


def legs():
    """Route every stretch with enough traffic on OSM and count the main signals by generation."""
    from scipy.sparse.csgraph import dijkstra

    from .osm_network import RailGraph, load_rail, xy

    expo = pd.concat([pd.read_parquet(f) for f in sorted(OUT.glob("exposure_*.parquet"))])
    agg = expo.groupby("key").agg(trains=("trains", "sum"), days=("days", "sum"), share_FV=("share_FV", "mean"),
                                  share_S=("share_S", "mean"), run_min=("run_min", "median"),
                                  eva_a=("eva_a", "first"), eva_b=("eva_b", "first"), a=("a", "first"),
                                  b=("b", "first")).reset_index()
    agg["trains_day"] = agg.trains / agg.days
    agg = agg[agg.trains_day >= MIN_DAY_TRAINS]
    by_uic, by_name = _station_coords()

    def coord(eva, name):
        e = str(eva).split(".")[0] if pd.notna(eva) else None
        if e and e in by_uic.index:
            return by_uic.loc[e]
        if name in by_name.index:
            return by_name.loc[name]
        return None

    df = load_rail()
    G = RailGraph(df)
    sig = pd.read_parquet(RAW / "osm" / "signals_de.parquet")
    sig_gen = dict(zip(sig.node_id, sig.gen))
    way_nodes = df.node_ids.to_numpy()
    g = G._graph(False)
    box = pd.read_parquet(RAW / "osm" / "signalboxes_de.parquet")
    bt = box["railway:signal_box"].fillna("").str.lower()
    box["btype"] = np.select([bt.str.contains("electronic|estw|digital"), bt.str.contains("electric|relay|track_diagram"),
                              bt.str.contains("mechanical")], ["electronic", "relay", "mechanical"], "")
    box = box[box.btype != ""]
    from scipy.spatial import cKDTree
    box_xy = np.c_[xy(box.lat.values, box.lon.values)]
    btree = cKDTree(box_xy)
    btypes = box.btype.to_numpy()
    rows = []
    for i, r in enumerate(agg.itertuples()):
        ca, cb = coord(r.eva_a, r.a), coord(r.eva_b, r.b)
        if ca is None or cb is None:
            continue
        axy, bxy = np.array(xy(ca.lat, ca.lon)), np.array(xy(cb.lat, cb.lon))
        straight = float(np.hypot(*(axy - bxy)))
        if straight < 0.3 or straight > 60:
            continue
        sa = G.tree.query_ball_point(axy, 1.0)
        sb = G.tree.query_ball_point(bxy, 1.0)
        if not sa or not sb:
            continue
        dist, pred, _ = dijkstra(g, indices=sa, return_predecessors=True, min_only=True, limit=3 * straight + 3)
        off = np.hypot(*(G.coords[sb] - bxy).T)
        best = sb[int(np.argmin(dist[sb] + off))]
        if not np.isfinite(dist[best]):
            continue
        path = [best]
        while pred[path[-1]] >= 0:
            path.append(pred[path[-1]])
        pairs = set(zip(path[:-1], path[1:])) | set(zip(path[1:], path[:-1]))
        ways = set(G.e_way[[k for k, (u, v) in enumerate(zip(G.e_from, G.e_to)) if (u, v) in pairs]]) \
            if len(pairs) < 0 else None
        # faster: edges of the path via a lookup built once
        if not hasattr(G, "_lk"):
            G._lk = {(u, v): k for k, (u, v) in enumerate(zip(G.e_from, G.e_to))}
            G._lk.update({(v, u): k for (u, v), k in list(G._lk.items())})
        ways = {G.e_way[G._lk[p]] for p in zip(path[:-1], path[1:]) if p in G._lk}
        cnt = {"mechanical": 0, "relay": 0, "electronic": 0, "other": 0}
        for w in ways:
            for n in way_nodes[w]:
                gname = sig_gen.get(n)
                if gname:
                    cnt[gname] += 1
        sub = df.iloc[list(ways)]
        L = sub.length_km.sum()
        bc = {"mechanical": 0, "relay": 0, "electronic": 0}
        for p in (axy, bxy):
            for k in btree.query_ball_point(p, 2.0):
                bc[btypes[k]] += 1
        rows.append({"key": r.key, "km": float(dist[best]), "km_ways": L, "straight_km": straight,
                     "trains_day": r.trains_day, "days": r.days, "share_FV": r.share_FV, "share_S": r.share_S,
                     "run_min": r.run_min,
                     "electrified": float((sub.is_el * sub.length_km).sum() / L) if L > 0 else np.nan,
                     "speed": float(np.nanmedian(sub.speed)) if len(sub) else np.nan,
                     "etcs_lzb": float(((sub.is_etcs | sub.is_lzb) * sub.length_km).sum() / L) if L > 0 else np.nan,
                     **{f"n_{k}": v for k, v in cnt.items()}, **{f"box_{k}": v for k, v in bc.items()}})
        if i % 500 == 0:
            print(f"{i}/{len(agg)}", flush=True)
    out = pd.DataFrame(rows)
    out.to_parquet(OUT / "legs.parquet", index=False)
    print(f"{len(out)} stretches routed", flush=True)
    return out


def segment_technology():
    """Signalling generation shares on the OSM route of every model corridor -> data/segment_technology.csv."""
    from .network import load_network
    from .osm_network import RailGraph, load_rail, xy

    net = load_network()
    df = load_rail()
    G = RailGraph(df)
    lk = {}
    for i, (u, v) in enumerate(zip(G.e_from, G.e_to)):
        lk.setdefault((u, v), i)
        lk.setdefault((v, u), i)
    sig = pd.read_parquet(RAW / "osm" / "signals_de.parquet")
    sig_gen = dict(zip(sig.node_id, sig.gen))
    way_nodes = df.node_ids.to_numpy()
    rows = []
    for s in net.segments.values():
        a = np.array(xy(net.nodes.loc[s.a, "lat"], net.nodes.loc[s.a, "lon"]))
        b = np.array(xy(net.nodes.loc[s.b, "lat"], net.nodes.loc[s.b, "lon"]))
        res = G.path(a, b, prefer_hs="NBS" in s.note)
        cnt = {"mechanical": 0, "relay": 0, "electronic": 0}
        if res is not None:
            nodes, _ = res
            ways = {G.e_way[lk[p]] for p in zip(nodes[:-1], nodes[1:]) if p in lk}
            for w in ways:
                for n in way_nodes[w]:
                    g = sig_gen.get(n)
                    if g in cnt:
                        cnt[g] += 1
        tot = sum(cnt.values())
        rows.append({"segment": s.id, "n_signals": tot,
                     **{f"sh_{k}": (v / tot if tot else np.nan) for k, v in cnt.items()}})
    out = pd.DataFrame(rows)
    out.to_csv(ROOT / "data" / "segment_technology.csv", index=False)
    print(out.describe().to_string())
    return out


# ------------------------------------------------------------------ regression
def dataset(min_signals=3):
    lg = pd.read_parquet(OUT / "legs.parquet")
    ev = pd.concat([pd.read_parquet(f) for f in sorted(OUT.glob("events_*.parquet"))])
    n = ev.groupby("key").agg(events=("start", "size"), ev_hours=("hours", "sum"), ev_delay=("delay_min", "sum"))
    d = lg.merge(n, left_on="key", right_index=True, how="left").fillna({"events": 0, "ev_hours": 0, "ev_delay": 0})
    sig = d[["n_mechanical", "n_relay", "n_electronic"]].sum(axis=1)
    d = d[(sig >= min_signals) & (d.km > 0.3) & (d.km < 3 * d.straight_km + 3)].copy()
    for k in ("mechanical", "relay", "electronic"):
        d[f"sh_{k}"] = d[f"n_{k}"] / sig[d.index]
    d["log_trains"] = np.log(d.trains_day)
    d["log_km"] = np.log(d.km)
    d["log_speed"] = np.log(d.speed.clip(30, 300).fillna(100))
    d["electrified"] = d.electrified.fillna(1.0)
    d["dominant"] = d[["sh_mechanical", "sh_relay", "sh_electronic"]].idxmax(axis=1).str[3:]
    return d


def fit(min_signals=3):
    import statsmodels.api as sm
    import statsmodels.formula.api as smf

    d = dataset(min_signals)
    form = "events ~ sh_mechanical + sh_relay + log_trains + log_km + share_FV + share_S + log_speed + electrified"
    off = np.log(d.days)
    res = {}
    pois = smf.glm(form, d, family=sm.families.Poisson(), offset=off).fit(cov_type="HC1")
    nb = smf.negativebinomial(form, d, offset=off).fit(disp=0, maxiter=200)
    for name, m in (("poisson", pois), ("negbin", nb)):
        ci = m.conf_int()
        res[name] = {k: {"rate_ratio": float(np.exp(m.params[k])), "lo": float(np.exp(ci.loc[k, 0])),
                         "hi": float(np.exp(ci.loc[k, 1])), "p": float(m.pvalues[k])}
                     for k in ("sh_mechanical", "sh_relay", "log_trains", "log_km")}
    # robustness: more conservative incident definition is handled by rerunning events with other thresholds;
    # here: dominant-technology groups and severity per incident
    grp = d.groupby("dominant").agg(stretches=("key", "size"), km=("km", "sum"),
                                    trains_day=("trains_day", "median"), events=("events", "sum"),
                                    days=("days", "sum"), ev_hours=("ev_hours", "sum"), ev_delay=("ev_delay", "sum"))
    grp["events_per_km_year"] = grp.events / (d.groupby("dominant").apply(lambda g: (g.km * g.days).sum()) / 365)
    grp["hours_per_event"] = grp.ev_hours / grp.events
    grp["delay_min_per_event"] = grp.ev_delay / grp.events
    res["groups"] = grp.reset_index().to_dict("records")
    res["n_stretches"] = len(d)
    res["n_events"] = int(d.events.sum())
    res["min_signals"] = min_signals
    res["definition"] = {"min_gain": MIN_GAIN, "min_trains": MIN_TRAINS, "min_day_trains": MIN_DAY_TRAINS}
    (RES / "infra_failure_rates.json").write_text(json.dumps(res, indent=2, default=float))
    print(nb.summary().tables[1])
    print(grp.to_string())
    print(json.dumps({k: res[k] for k in ("poisson", "negbin")}, indent=1))
    return res, d


def residual_fit():
    """Unexplained delay of the calibrated simulation (corridor extra delay, per direction and train class)
    regressed on the signalling generation of the corridor.

    Target: extra minutes per 100 km (calibrated ``extra_min`` for ICE/IC, ``extra_reg`` for regional), so that
    long corridors are comparable. Controls: traffic per track, number of tracks, urban share, ETCS/LZB share.
    Corridors whose calibrated value is exactly 0 carried no information in the calibration and are dropped.
    """
    import statsmodels.formula.api as smf

    from .network import load_network
    from .sim import build_trains, month_timetable

    cal = pd.read_csv(ROOT / "data" / "segment_delay_calibration.csv")
    tech = pd.read_csv(ROOT / "data" / "segment_technology.csv")
    seg = pd.read_csv(ROOT / "data" / "segments.csv")
    net = load_network()
    tt, bg = month_timetable("2026-05")
    net.bg_file = str(bg)
    use = {}
    for tr in build_trains(net, tt_file=tt):
        for st in tr.steps:
            use[st[0]] = use.get(st[0], 0) + 1
    seg["trains_day"] = seg.id.map(use).fillna(0)
    d = cal.merge(tech, on="segment").merge(seg[["id", "length_km", "tracks", "urban_share", "trains_day", "etcs"]],
                                            left_on="segment", right_on="id")
    d = d[d.n_signals >= 5].copy()
    d["per_track"] = np.log1p(d.trains_day / d.tracks)
    d["log_tracks"] = np.log(d.tracks)
    out = {}
    for col, name in (("extra_min", "FV"), ("extra_reg", "regional")):
        x = d[d[col] != 0].copy()
        x["y"] = 100 * x[col] / x.length_km
        m = smf.wls("y ~ sh_mechanical + sh_relay + per_track + log_tracks + urban_share + etcs", x,
                    weights=x.length_km).fit(cov_type="HC1")
        ci = m.conf_int()
        out[name] = {k: {"coef_min_per_100km": float(m.params[k]), "lo": float(ci.loc[k, 0]),
                         "hi": float(ci.loc[k, 1]), "p": float(m.pvalues[k])} for k in ("sh_mechanical", "sh_relay")}
        out[name]["n"] = int(len(x))
        out[name]["r2"] = float(m.rsquared)
        print(name, m.summary().tables[1], f"n={len(x)} R2={m.rsquared:.2f}")
    (RES / "infra_residual_fit.json").write_text(json.dumps(out, indent=2))
    return out, d


def _line_num(line):
    head = line.partition(" | ")[0].split()
    return re.sub(r"[^0-9]", "", "".join(head[1:])), head[0] if head else ""


def _ends(line):
    return frozenset(x.strip() for x in line.partition(" | ")[2].split(" – "))


def match_fleet(lines: pd.Series, fleet: pd.DataFrame) -> pd.Series:
    """Index of the fleet row for each observed line key: same line number and same end stations;
    else same line number and one shared end station (short-turn variants). The product prefix is ignored
    (its spelling changes between months, e.g. "RE 1" vs "NX RE1")."""
    exact, partial = {}, {}
    for i, l in fleet.line.items():
        num, prod = _line_num(l)
        cls = "FV" if prod in ("ICE", "IC", "EC", "ECE") else prod
        exact[(num, _ends(l))] = i
        for e in _ends(l):
            partial.setdefault((num, e), i)
    out = {}
    for l in lines.unique():
        num, prod = _line_num(l)
        ends = _ends(l)
        i = exact.get((num, ends))
        if i is None and num:                     # FV runs without line number need both ends
            for e in ends:
                i = partial.get((num, e))
                if i is not None:
                    break
        out[l] = i
    return lines.map(out)


def vehicle_fit():
    """Vehicle-like event and cancellation rates per line against fleet age and traction."""
    import statsmodels.api as sm
    import statsmodels.formula.api as smf

    fleet = pd.read_csv(ROOT / "data" / "line_fleet.csv")
    fleet = fleet[fleet.series.notna()]
    li = pd.concat([pd.read_parquet(f) for f in sorted(OUT.glob("lines_*.parquet"))])
    li = li[li.cat.isin(["FV", "NV", "S"])]
    li["fi"] = match_fleet(li.line, fleet)
    li = li[li.fi.notna()]
    g = li.groupby("fi").agg(run_min=("run_min", "sum"), legs=("legs_obs", "sum"), veh=("veh_events", "sum"),
                             veh_delay=("veh_delay", "sum"), trips=("trips", "sum"), full=("full_cancel", "sum"),
                             n_tail=("tail_cancel", "sum"),
                             tail_clean=("tail_clean", "sum"), cat=("cat", "first"))
    d = fleet.join(g, how="inner")
    d = d[d.trips > 500].copy()
    d["age"] = 2026 - d.build_year_typical
    d["log_run"] = np.log(d.run_min)
    d["veh_per_mio_min"] = 1e6 * d.veh / d.run_min
    d["tail_per_1000"] = 1000 * d.n_tail / d.trips
    d["full_per_1000"] = 1000 * d.full / d.trips
    res = {"n_lines": int(len(d))}
    d["tail_clean"] = d.tail_clean.round()
    for y, expo in (("veh", "run_min"), ("n_tail", "trips"), ("tail_clean", "trips"), ("full", "trips")):
        for spec, data in (("all", d), ("high_medium", d[d.confidence.isin(["high", "medium"])])):
            m = smf.glm(f"{y} ~ age + C(traction) + C(cat)", data, family=sm.families.NegativeBinomial(alpha=0.5),
                        offset=np.log(data[expo])).fit(cov_type="HC1")
            ci = m.conf_int()
            res[f"{y}_{spec}"] = {"rr_per_10y": float(np.exp(10 * m.params["age"])),
                                  "lo": float(np.exp(10 * ci.loc["age", 0])),
                                  "hi": float(np.exp(10 * ci.loc["age", 1])), "p": float(m.pvalues["age"]),
                                  "n": int(len(data))}
            print(y, spec, res[f"{y}_{spec}"])
    d["age_band"] = pd.cut(d.age, [0, 5, 10, 15, 20, 40], labels=["≤5", "6–10", "11–15", "16–20", ">20"])
    band = d.groupby("age_band", observed=True).apply(lambda x: pd.Series({
        "lines": len(x), "veh_per_mio_min": 1e6 * x.veh.sum() / x.run_min.sum(),
        "tail_per_1000": 1000 * x.n_tail.sum() / x.trips.sum(),
        "tail_clean_per_1000": 1000 * x.tail_clean.sum() / x.trips.sum(), "full_per_1000": 1000 * x.full.sum() / x.trips.sum()}))
    print(band.round(2).to_string())
    res["bands"] = band.reset_index().astype({"age_band": str}).to_dict("records")
    (RES / "vehicle_failure_rates.json").write_text(json.dumps(res, indent=2, default=float))
    d.to_csv(RES / "vehicle_failure_lines.csv", index=False)
    return res, d


if __name__ == "__main__":
    {"events": events, "legs": legs, "fit": fit, "segments": segment_technology,
     "residual": residual_fit, "vehicles": vehicle_fit}[sys.argv[1]]()
