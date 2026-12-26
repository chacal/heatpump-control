"""Loaders for the shadow-mode period (2026-10-15 onwards), shared by cold_bias.py, refit_cold.py
and closed_loop.py. (DEV-1)

Reads from one directory (default analysis/data):
- rounds.jsonl: the service's round log (haukkakallio /srv/heatpump-control/rounds.jsonl)
- bed15.txt: 15-min bedroom means from the sensor archive, `<UTC YYYY-MM-DDTHH:MM> <sensor> <mean> <n>`
  (readings outside 15-35 °C dropped before averaging)
- prom/<Metric>_<chunk>.json: 5-min Prometheus range queries of heatpump_<Metric> (Compressor,
  CompressorSpeed, SecondaryCircuitFlowTemp, SecondaryCircuitReturnTemp, TempOutdoor,
  CompressorStarts, RoomTempNormal, RoomTempReduced, HeatingCurveLevel, HeatingCurveSlope)
- rad.txt: hourly measured global radiation (fetch_radiation.py)
- prom/HeatPowerHeating_<chunk>.json: the pump's own calculated heat output, W (since 2026-11-16)

`slots()` returns 15-min rows keyed by UTC unix time: bedroom median (median of the bedroom
means, at least two), outdoor (the pump's sensor), radiation, heat in model units (compressor
speed x 0.0892 kWh/%-h while on in heating mode, flow < 40 °C), `heat_pw` (the pump's own heat
reading in heating mode, kW, scaled into the same units: x 0.0892 / 0.0965, its W per % speed
on 2026-11-16..20; None before the reading exists) and the pump's settings.
"""

import collections
import glob
import json
import os
import statistics as st

Q = 900
K_HEAT = 0.0892
PW_SCALE = 0.0892 / 0.0965  # the speed units of the 2026-11 calibration, at mid-November heat per %


def load_prom(d: str, metric: str) -> dict[int, float]:
    out = {}
    for f in sorted(glob.glob(f"{d}/prom/{metric}_*.json")):
        r = json.load(open(f))["data"]["result"]
        if r:
            out.update({int(t): float(v) for t, v in r[0]["values"]})
    return out


def load_bedrooms(d: str) -> dict[int, float]:
    import datetime as dt

    by = collections.defaultdict(dict)
    for line in open(f"{d}/bed15.txt"):
        ts, s, t, n = line.split()
        if int(n) < 5:
            continue
        at = int(dt.datetime.fromisoformat(ts + "+00:00").timestamp())
        by[at][s] = float(t)
    return {t: st.median(v.values()) for t, v in by.items() if len(v) >= 2}


def load_rad(path: str) -> dict[int, float]:
    return {int(a): float(b) for a, b in (line.split() for line in open(path))}


def slots(d: str = "analysis/data") -> dict[int, dict]:
    pm = {m: load_prom(d, m) for m in ("Compressor", "CompressorSpeed", "SecondaryCircuitFlowTemp", "SecondaryCircuitReturnTemp",
                                        "TempOutdoor", "CompressorStarts", "RoomTempNormal", "RoomTempReduced",
                                        "HeatingCurveLevel", "HeatingCurveSlope", "HeatPowerHeating")}
    tin = load_bedrooms(d)
    rad = load_rad(f"{d}/rad.txt")
    acc = collections.defaultdict(lambda: collections.defaultdict(list))
    for t, on in pm["Compressor"].items():
        q = t - t % Q
        a = acc[q]
        sp = pm["CompressorSpeed"].get(t, 0.0)
        flow = pm["SecondaryCircuitFlowTemp"].get(t, 0.0)
        heating = on > 0 and flow < 40
        a["heat"].append(sp * K_HEAT if heating else 0.0)
        if t in pm["HeatPowerHeating"]:
            a["heat_pw"].append(pm["HeatPowerHeating"][t] / 1000 * PW_SCALE if heating else 0.0)
        a["dhw"].append(1.0 if on > 0 and flow >= 40 else 0.0)
        for m, key in (("TempOutdoor", "tout"), ("SecondaryCircuitReturnTemp", "ret"), ("CompressorStarts", "starts"),
                       ("RoomTempNormal", "normal"), ("RoomTempReduced", "reduced"), ("HeatingCurveLevel", "level"),
                       ("HeatingCurveSlope", "slope")):
            if t in pm[m]:
                a[key].append(pm[m][t])
        a["on"].append(1.0 if on > 0 else 0.0)
    out = {}
    for q, a in acc.items():
        if q not in tin or not a["tout"] or len(a["heat"]) < 2:
            continue
        h = q - q % 3600
        if h not in rad:
            continue
        out[q] = {
            "t": q, "tin": tin[q], "tout": st.mean(a["tout"]), "rad": rad[h], "heat": st.mean(a["heat"]),
            "heat_pw": st.mean(a["heat_pw"]) if len(a["heat_pw"]) >= 2 else None,
            "dhw": st.mean(a["dhw"]), "on": st.mean(a["on"]), "ret": st.mean(a["ret"]) if a["ret"] else None,
            "starts": max(a["starts"]) if a["starts"] else None,
            "normal": a["normal"][-1] if a["normal"] else None, "reduced": a["reduced"][-1] if a["reduced"] else None,
            "level": a["level"][-1] if a["level"] else None, "slope": a["slope"][-1] if a["slope"] else None,
        }
    return out


def rounds(d: str = "analysis/data") -> list[dict]:
    return [json.loads(line) for line in open(f"{d}/rounds.jsonl")]


DATA = os.environ.get("HP_DATA", "analysis/data")
