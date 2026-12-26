"""Why did the model run warm in the cold spell of 2026-12-09..15? Decomposes the shadow log's
12-h error of the program prediction (bedroom median) into its parts. (DEV-1)

For each logged round on the hour, starting from the round's own room and slab:
  A  the logged program prediction (FMI forecast, heat from the curve)
  B  replayed with today's model (should equal A)
  C  as B with the measured outdoor temperature and radiation: B - C is the forecast's part
  D  as C but driven by the measured heat: C - D is the curve's heat error, D the house nodes'
Also the heat: from the curve (C) vs measured, kWh per 12 h.

Args: [data dir] (shadow.py's inputs); run from the repo root.
"""

import collections
import datetime as dt
import runpy
import statistics as st
import sys
from zoneinfo import ZoneInfo

HERE = __file__.rsplit("/", 1)[0]
sh = runpy.run_path(f"{HERE}/shadow.py")
D = sys.argv[1] if len(sys.argv) > 1 else sh["DATA"]
sys.path.insert(0, f"{HERE}/../src")
from heatpump_control.model import Curve, House  # noqa: E402

TZ = ZoneInfo("Europe/Helsinki")
Q, H = 900, 48  # 12 h in slots


def cls(t: float) -> str:
    return "cold <-1" if t < -1 else ("cool -1..3" if t < 3 else "mild >=3")


def normal_active(t: int) -> bool:
    h = dt.datetime.fromtimestamp(t, TZ).hour
    return h >= 21 or h < 7


def run(house: House, start: dict, t0: int, rows, src: str, curve: Curve):
    """Room after H slots; rows: per slot (tout, rad, measured heat)."""
    tr, ts, heat_sum = start["tr"], start["ts"], 0.0
    for i, (tout, rad, hm) in enumerate(rows):
        sp = 23.0 if normal_active(t0 + i * Q) else 18.0
        q = hm if src == "measured" else house.heat_kw(curve.flow_c(sp, tout), ts)
        heat_sum += q * 0.25
        tr, ts = house.step(tr, ts, tout, rad, q, 0.25)
    return tr, heat_sum


def decompose(house: House, data, rounds_, measured_slab=None):
    out = []
    for r in rounds_:
        at = dt.datetime.fromisoformat(r["at"])
        if at.minute != 0:
            continue
        t0 = int(dt.datetime.fromisoformat(r["slots"]["start"]).timestamp())
        s = r["slots"]
        if len(s["program_t_room"]) < H:
            continue
        meas = [data.get(t0 + i * Q) for i in range(H)]
        end = data.get(t0 + (H - 1) * Q)
        if end is None or sum(m is None for m in meas) > 2:
            continue
        # fill single missing slots with the previous one
        for i in range(H):
            if meas[i] is None:
                meas[i] = meas[i - 1] if i else next(m for m in meas if m)
        curve = Curve(r["pump"]["curve_level"], r["pump"]["curve_slope"])
        start = {"tr": r["t_room"], "ts": r["t_slab"] if measured_slab is None else measured_slab(t0, r)}
        fc = [(s["t_out"][i], s["radiation"][i], 0.0) for i in range(H)]
        ms = [(m["tout"], m["rad"], m["heat"]) for m in meas]
        b, _ = run(house, start, t0, fc, "curve", curve)
        c, hc = run(house, start, t0, ms, "curve", curve)
        dd, hm = run(house, start, t0, ms, "measured", curve)
        y = end["tin"]
        out.append({
            "t0": t0, "day": dt.datetime.fromtimestamp(t0, TZ).date(), "A": s["program_t_room"][H - 1] - y,
            "B": b - y, "C": c - y, "D": dd - y, "heat_curve": hc, "heat_meas": hm,
            "tout": st.mean(m["tout"] for m in meas), "tout_fc": st.mean(s["t_out"][:H]),
            "rad": st.mean(m["rad"] for m in meas), "rad_fc": st.mean(s["radiation"][:H]),
            "ts": start["ts"],
        })
    return out


def table(rows, key="day"):
    g = collections.defaultdict(list)
    for x in rows:
        g[x[key] if key != "class" else cls(daily_tout[x["day"]])].append(x)
    print(f"{'':12} {'n':>3} {'tout':>5} {'fc-meas':>7} {'A':>6} {'B':>6} {'C':>6} {'D':>6} {'heat curve/meas':>16} {'rad fc/meas':>12}")
    for k, v in sorted(g.items(), key=lambda kv: str(kv[0])):
        m = lambda f: st.mean(x[f] for x in v)  # noqa: E731
        print(f"{str(k):12} {len(v):3} {m('tout'):5.1f} {m('tout_fc') - m('tout'):+7.2f} {m('A'):+6.2f} {m('B'):+6.2f} {m('C'):+6.2f} {m('D'):+6.2f}"
              f" {m('heat_curve'):7.1f}/{m('heat_meas'):5.1f}   {m('rad_fc'):5.0f}/{m('rad'):4.0f}")


if __name__ == "__main__":
    data = sh["slots"](D)
    rs = sh["rounds"](D)
    daily = collections.defaultdict(list)
    for x in data.values():
        daily[dt.datetime.fromtimestamp(x["t"], TZ).date()].append(x["tout"])
    daily_tout = {k: st.mean(v) for k, v in daily.items()}
    rows = decompose(House(), data, rs)
    print(f"{len(rows)} rounds; 12-h error (model - measured), K. MAE A {st.mean(abs(x['A']) for x in rows):.2f}")
    table(rows)
    print()
    table(rows, "class")
else:
    daily_tout = {}
