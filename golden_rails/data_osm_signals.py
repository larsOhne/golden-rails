"""Signalling technology from OpenStreetMap: main signals and signal boxes (interlockings).

Technology generation of a signal (proxy for the interlocking behind it):
  mechanical   semaphore signals (form signals): mechanical / electro-mechanical interlocking
  relay        Hp / Sv light signals: relay interlocking (SpDrS, 1950s-1990s)
  electronic   Ks / Hl(new) light signals or ETCS block markers: electronic / digital interlocking (ESTW, DSTW)
Signal boxes carry ``railway:signal_box`` = mechanical / electromechanical / relay / electronic / digital.

Source: Geofabrik state extracts (as in data_osm.py), © OpenStreetMap contributors, ODbL 1.0.

    python -m golden_rails.data_osm_signals
"""
from __future__ import annotations

import subprocess
import sys

import osmium
import pandas as pd

from .data_osm import HF, RAW, STATES

SIG_TAGS = ["railway:signal:main", "railway:signal:main:form", "railway:signal:combined",
            "railway:signal:combined:form", "railway:signal:distant", "railway:signal:distant:form",
            "railway:signal:train_protection", "railway:signal:direction", "ref", "railway:position"]
BOX_TAGS = ["railway:signal_box", "name", "railway:ref", "operator", "start_date"]


def generation(tags: dict) -> str | None:
    """Technology generation of one signal node, None if it is not a main/combined signal."""
    main = tags.get("railway:signal:main") or ""
    comb = tags.get("railway:signal:combined") or ""
    form = tags.get("railway:signal:main:form") or tags.get("railway:signal:combined:form") or ""
    tp = tags.get("railway:signal:train_protection") or ""
    if "etcs" in tp.lower():
        return "electronic"
    if not (main or comb):
        return None
    if form == "semaphore":
        return "mechanical"
    s = (main + " " + comb).lower()
    if "ks" in s:
        return "electronic"
    if "hl" in s:                 # former DR light signals: mostly relay interlockings
        return "relay"
    if "hp" in s or "sv" in s:
        return "relay"
    return "other"


class SigHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.sig, self.box = [], []

    def node(self, n):
        rw = n.tags.get("railway")
        if rw == "signal":
            t = {k: n.tags.get(k) for k in SIG_TAGS}
            g = generation(t)
            if g:
                self.sig.append({"node_id": n.id, "lat": n.location.lat, "lon": n.location.lon, "gen": g, **t})
        elif rw in ("signal_box", "interlocking") or n.tags.get("building") == "signal_box":
            self.box.append({"node_id": n.id, "lat": n.location.lat, "lon": n.location.lon,
                             **{k: n.tags.get(k) for k in BOX_TAGS}})

    def way(self, w):           # signal boxes mapped as buildings
        if w.tags.get("railway") in ("signal_box", "interlocking"):
            try:
                n = w.nodes[0]
                self.box.append({"node_id": -w.id, "lat": n.lat, "lon": n.lon,
                                 **{k: w.tags.get(k) for k in BOX_TAGS}})
            except (osmium.InvalidLocationError, IndexError):
                pass


def extract_state(state):
    out = RAW / f"signals_{state}.parquet"
    if out.exists():
        return
    pbf = RAW / f"{state}-latest.osm.pbf"
    if not pbf.exists():
        subprocess.run(["curl", "-sSfL", "--retry", "4", "-o", str(pbf), f"{HF}/{state}-latest.osm.pbf"], check=True)
    h = SigHandler()
    h.apply_file(str(pbf), locations=True, idx="flex_mem")
    s = pd.DataFrame(h.sig)
    s["state"] = state
    s.to_parquet(out, index=False)
    b = pd.DataFrame(h.box)
    b["state"] = state
    b.to_parquet(RAW / f"signalboxes_{state}.parquet", index=False)
    pbf.unlink()
    print(f"{state}: {len(s)} main signals ({s.gen.value_counts().to_dict()}), {len(b)} signal boxes", flush=True)


def merge():
    s = pd.concat([pd.read_parquet(RAW / f"signals_{x}.parquet") for x in STATES]).drop_duplicates("node_id")
    b = pd.concat([pd.read_parquet(RAW / f"signalboxes_{x}.parquet") for x in STATES]).drop_duplicates("node_id")
    s.to_parquet(RAW / "signals_de.parquet", index=False)
    b.to_parquet(RAW / "signalboxes_de.parquet", index=False)
    print(f"Germany: {len(s)} main signals {s.gen.value_counts().to_dict()}; {len(b)} signal boxes "
          f"{b['railway:signal_box'].value_counts().to_dict()}")


if __name__ == "__main__":
    for st in sys.argv[1:] or STATES:
        extract_state(st)
    merge()
