"""Refit the pump's heat from its curve on the shadow period 2026-11-16..12-26, to remove the
model's warm bias in the cold (DEV-1, 2026-12-26).

Cause (cold_bias.py and this script): the old heat line, clip(0.428 x (curve flow - slab) + 1.70),
gives 1.2-2.2 kW while the Reduced setpoint is active on a cold day (curve flow 0-1 K over the
slab), where the pump delivered 0.1-0.8 kW: below ~2 K over the slab it runs only now and then.
In Normal it gave too little (4.8 vs 5.4 kW at -4..-1 °C). Reduced holds 14 h a day, so a cold day
came out ~4 kWh too warm per 12 h. Also the compressor speed overstates the heat in the cold: the
pump's own heat reading per % speed falls from ~95 W (>= 3 °C) to ~89 W (< -4 °C) and drifted down
~6 % since mid-November (the ground loop cooling, a guess), so a slab observed from the speed runs
warm in the cold.

Model: heat = clip(min(k (flow - slab) + offset, ramp (flow - slab - from)), 0, max), fitted on the
pump's heat reading (scaled to the old speed units, shadow.py) against the curve's flow and the
observed slab; then UA and the free gains on 12-h closed-loop room predictions (heat from the
curve, measured weather), every hour. Slab and room capacities and their coupling stay (a free
refit of those overfit in 2026-11).

Held out: 4 folds by day (day number mod 4), each day predicted by the fit on the other three
folds; and a stricter split, the whole cold spell 12-09..15 out of the fit. Reported per outdoor
class (the local day's mean): MAE and bias at 12 h, for (a) the closed loop with measured weather
and (b) the logged rounds replayed (FMI forecast as logged, the round's room; old model: the
round's own slab, new: the slab observed from the heat reading).

Result 2026-12-26 (12-h MAE / bias, K, before -> after): held out by day, replayed rounds:
cold < -1 °C (196) 0.41/+0.25 -> 0.33/+0.07, -1..3 (351) 0.27/+0.01 -> 0.23/-0.06, >= 3 (229)
0.27/-0.07 -> 0.21/-0.02; closed loop: cold 0.41/+0.29 -> 0.34/+0.09, mild 0.22/-0.06 ->
0.23/-0.00. The slab from the heat reading instead of the speed is worth half of it (cold +0.13
with the speed). But with the whole spell 12-09..15 out of the fit it doesn't improve (+0.33 ->
+0.33): the Nov cold days (11-25..27, -0.3 K driven by the measured heat) pull the other way, and
12-09/10/12 stay +0.3..+0.5 K even driven by the pump's measured heat, so part of the spell is
day-to-day error the inputs don't explain (the fireplace on other cold days is a guess).
All days: k 0.555, offset 1.61, ramp 0.92 from -0.17 K, max 8.0, UA 0.166, gains 1.18 (model.py).

Args: [data dir] (shadow.py's inputs). Prints the fitted parameters and the tables.
"""

import collections
import dataclasses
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

TZ, UTC = ZoneInfo("Europe/Helsinki"), dt.UTC
Q, H12 = 900, 48
FROM = int(dt.datetime(2026, 11, 16, 16, tzinfo=UTC).timestamp())  # the heat reading exists
EVAL_FROM = dt.date(2026, 11, 18)
SPELL = (dt.date(2026, 12, 9), dt.date(2026, 12, 15))
OLD = House(heat_ramp_kw_per_k=1e6, heat_ramp_from_k=-100.0, heat_kw_per_k=0.428, heat_offset_kw=1.70, heat_max_kw=5.41,
            ua_kw_per_k=0.150, free_gain_kw=0.83)

data = sh["slots"](D)
seq = [x for x in sorted(data.values(), key=lambda x: x["t"]) if x["t"] >= FROM]
for x in seq:
    loc = dt.datetime.fromtimestamp(x["t"], TZ)
    x["day"] = loc.date()
    x["sp"] = x["normal"] if (loc.hour >= 21 or loc.hour < 7) else x["reduced"]
    x["cf"] = Curve(x["level"], x["slope"]).flow_c(x["sp"], x["tout"])
daily = collections.defaultdict(list)
for x in seq:
    daily[x["day"]].append(x["tout"])
DAY_TOUT = {k: st.mean(v) for k, v in daily.items()}
DAYS = sorted(d for d in DAY_TOUT if d >= EVAL_FROM)


def cls(day) -> str:
    t = DAY_TOUT[day]
    return "cold < -1" if t < -1 else ("cool -1..3" if t < 3 else "mild >= 3")


def observe(house: House, key: str) -> dict[int, float]:
    """The slab per slot from the measured heat, room pinned; restarts from the return
    temperature after a gap."""
    out, ts, prev = {}, None, None
    for x in seq:
        heat = x[key] if x[key] is not None else x["heat"]
        if prev is None or x["t"] - prev != Q:
            ts = (x["ret"] - 0.46) if x["ret"] is not None else x["tin"] + 1.0
        out[x["t"]] = ts
        ts += (heat - house.slab_room_kw_per_k * (ts - x["tin"])) * 0.25 / house.slab_kwh_per_k
        prev = x["t"]
    return out


def window(t0: int):
    rows = [data.get(t0 + i * Q) for i in range(H12)]
    if data.get(t0 + (H12 - 1) * Q) is None or sum(r is None for r in rows) > 2 or rows[0] is None:
        return None
    for i in range(1, H12):
        rows[i] = rows[i] or rows[i - 1]
    return rows


STARTS = []
for x in seq:
    if x["t"] % 3600 == 0 and x["day"] >= EVAL_FROM and "cf" in x:
        w = window(x["t"])
        if w is not None and all("cf" in r for r in w):
            STARTS.append((x, w))


def closed_loop(house: House, slab: dict[int, float], days: set) -> list[tuple]:
    """(day, error at 4, 8, 12 h) of each hourly 12-h run, heat from the curve, measured weather."""
    out = []
    for x, w in STARTS:
        if x["day"] not in days:
            continue
        tr, ts, errs = x["tin"], slab[x["t"]], []
        for i, r in enumerate(w):
            tr, ts = house.step(tr, ts, r["tout"], r["rad"], house.heat_kw(r["cf"], ts), 0.25)
            if i in (15, 31, 47):
                errs.append(tr - r["tin"])
        out.append((x["day"], *errs))
    return out


def descend(f, p: dict, steps: dict, lo: dict) -> dict:
    cur = f(p)
    for _ in range(80):
        improved = False
        for k in steps:
            for sgn in (1, -1):
                q = dict(p)
                q[k] = max(p[k] + sgn * steps[k], lo.get(k, -1e9))
                s = f(q)
                if s < cur - 1e-9:
                    p, cur, improved = q, s, True
        if not improved:
            steps = {k: v / 2 for k, v in steps.items()}
            if all(v < 1e-3 for v in steps.values()):
                break
    return p


HEAT0 = {"heat_kw_per_k": 0.5, "heat_offset_kw": 1.7, "heat_ramp_kw_per_k": 1.2, "heat_ramp_from_k": 0.3, "heat_max_kw": 8.0}


def fit(days: set) -> House:
    base = dataclasses.replace(OLD, heat_ramp_kw_per_k=1.2, heat_ramp_from_k=0.3)
    slab = observe(base, "heat_pw")
    pts = [(x["cf"] - slab[x["t"]], x["heat_pw"]) for x in seq if x["day"] in days and x["heat_pw"] is not None and "cf" in x]

    def sse(p):
        h = dataclasses.replace(base, **p)
        return sum((min(h.heat_max_kw, max(0.0, min(h.heat_kw_per_k * dx + h.heat_offset_kw, h.heat_ramp_kw_per_k * (dx - h.heat_ramp_from_k)))) - y) ** 2
                   for dx, y in pts) / len(pts)

    hp = descend(sse, dict(HEAT0), {"heat_kw_per_k": 0.1, "heat_offset_kw": 0.3, "heat_ramp_kw_per_k": 0.3, "heat_ramp_from_k": 0.3, "heat_max_kw": 1.0},
                 {"heat_ramp_kw_per_k": 0.2, "heat_max_kw": 3.0})
    house = dataclasses.replace(base, **hp)
    slab = observe(house, "heat_pw")

    def mse(p):
        e = closed_loop(dataclasses.replace(house, **p), slab, days)
        return sum(a * a + b * b + c * c for _, a, b, c in e) / len(e)

    hp2 = descend(mse, {"ua_kw_per_k": house.ua_kw_per_k, "free_gain_kw": house.free_gain_kw}, {"ua_kw_per_k": 0.02, "free_gain_kw": 0.2},
                  {"ua_kw_per_k": 0.05, "free_gain_kw": 0.0})
    return dataclasses.replace(house, **hp2)


def replay(house: House, slab: dict | None, days: set) -> list[tuple]:
    """Logged rounds on the hour, as the service saw them (forecast weather), 12-h error."""
    out = []
    for r in ROUNDS:
        t0 = int(dt.datetime.fromisoformat(r["slots"]["start"]).timestamp())
        day = dt.datetime.fromtimestamp(t0, TZ).date()
        if t0 % 3600 or day not in days or len(r["slots"]["t_out"]) < H12:
            continue
        end = data.get(t0 + (H12 - 1) * Q)
        if end is None:
            continue
        ts = r["t_slab"] if slab is None else slab.get(t0)
        if ts is None:
            continue
        s, tr = r["slots"], r["t_room"]
        curve = Curve(r["pump"]["curve_level"], r["pump"]["curve_slope"])
        for i in range(H12):
            loc = dt.datetime.fromtimestamp(t0 + i * Q, TZ)
            sp = r["pump"]["normal_c"] if (loc.hour >= 21 or loc.hour < 7) else r["pump"]["reduced_c"]
            tr, ts = house.step(tr, ts, s["t_out"][i], s["radiation"][i], house.heat_kw(curve.flow_c(sp, s["t_out"][i]), ts), 0.25)
        out.append((day, tr - end["tin"]))
    return out


ROUNDS = [r for r in sh["rounds"](D) if r["at"][14:16] == "00"]


def by_class(errs: list[tuple], col: int = -1) -> dict:
    g = collections.defaultdict(list)
    for e in errs:
        g[cls(e[0])].append(e[col])
        g["all"].append(e[col])
    return {k: (st.mean(abs(v) for v in vs), st.mean(vs), len(vs)) for k, vs in g.items()}


def show(title: str, before: dict, after: dict) -> None:
    print(f"\n{title}\n  {'class':12} {'n':>4}  {'MAE before':>10} {'bias before':>11}  {'MAE after':>9} {'bias after':>10}")
    for k in ("cold < -1", "cool -1..3", "mild >= 3", "all"):
        if k in before:
            b, a = before[k], after[k]
            print(f"  {k:12} {b[2]:4}  {b[0]:10.2f} {b[1]:+11.2f}  {a[0]:9.2f} {a[1]:+10.2f}")


if __name__ == "__main__":
    slab_old = observe(OLD, "heat")  # the service's slab: from the compressor speed
    folds = [set(d for i, d in enumerate(DAYS) if i % 4 == k) for k in range(4)]
    cl_b, cl_a, rp_b, rp_a = [], [], [], []
    for k, test in enumerate(folds):
        h = fit(set(DAYS) - test)
        print(f"fold {k}: k {h.heat_kw_per_k:.3f} off {h.heat_offset_kw:.2f} ramp {h.heat_ramp_kw_per_k:.2f} from {h.heat_ramp_from_k:.2f}"
              f" max {h.heat_max_kw:.2f}  UA {h.ua_kw_per_k:.3f} gains {h.free_gain_kw:.2f}")
        slab_new = observe(h, "heat_pw")
        cl_b += closed_loop(OLD, slab_old, test)
        cl_a += closed_loop(h, slab_new, test)
        rp_b += replay(OLD, None, test)
        rp_a += replay(h, slab_new, test)
    show("(a) closed loop, measured weather, 12 h, held out by day (4 folds)", by_class(cl_b), by_class(cl_a))
    show("(b) logged rounds replayed (forecast weather), 12 h, held out by day (4 folds)", by_class(rp_b), by_class(rp_a))

    spell = {d for d in DAYS if SPELL[0] <= d <= SPELL[1]}
    h = fit(set(DAYS) - spell)
    slab_new = observe(h, "heat_pw")
    print(f"\nspell out: k {h.heat_kw_per_k:.3f} off {h.heat_offset_kw:.2f} ramp {h.heat_ramp_kw_per_k:.2f} from {h.heat_ramp_from_k:.2f}"
          f" max {h.heat_max_kw:.2f}  UA {h.ua_kw_per_k:.3f} gains {h.free_gain_kw:.2f}")
    show("(b) logged rounds replayed, the cold spell 12-09..15 held out", by_class(replay(OLD, None, spell)), by_class(replay(h, slab_new, spell)))
    show("(a) closed loop, the cold spell 12-09..15 held out", by_class(closed_loop(OLD, slab_old, spell)), by_class(closed_loop(h, slab_new, spell)))

    h = fit(set(DAYS))
    print(f"\nall days (the model's values): k {h.heat_kw_per_k:.3f} off {h.heat_offset_kw:.2f} ramp {h.heat_ramp_kw_per_k:.2f}"
          f" from {h.heat_ramp_from_k:.2f} max {h.heat_max_kw:.2f}  UA {h.ua_kw_per_k:.3f} gains {h.free_gain_kw:.2f}")
    slab_new = observe(h, "heat_pw")
    per_day = collections.defaultdict(lambda: [[], []])
    for (d, e), (_, e2) in zip(replay(OLD, None, set(DAYS)), replay(h, slab_new, set(DAYS))):
        per_day[d][0].append(e)
        per_day[d][1].append(e2)
    print("in-sample per day, replayed rounds 12-h bias old -> new: " + "  ".join(
        f"{d:%m-%d} {DAY_TOUT[d]:+.1f}° {st.mean(a):+.2f}->{st.mean(b):+.2f}" for d, (a, b) in sorted(per_day.items()) if SPELL[0] <= d <= SPELL[1]))
