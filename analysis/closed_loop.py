"""Closed-loop backtest before M3: the planner against the pump's own program, and two dumb
schedules. (DEV-1, 2026-12-26)

The bar for M3 (Jouni, 2026-12-26): better comfort than the program at the same or lower cost.
Periods: the shadow period 2026-11-18..12-26 and last winter 2025-12-01..2026-02-28. Last winter
the pump ran other settings (Normal 20, Reduced 10, no schedule, curve -8/-7), so for a fair
comparison every strategy here runs today's pump (curve -9/0.6, Normal 23 / Reduced 18) on both
periods, and the refit house model (model.py, 2026-12-26) is the world: the planner plans with the
same model it is judged by, and the weather "forecast" is the actual weather. Both flatter the
planner; the program's numbers are the model's, not the measured house (in the shadow period
the measured bedrooms were below 20 for longer than the model's program says, on the cold days).

Strategies: `program` (Normal 21-07), `normal 21-09` (two more hours of Normal in the morning),
`curve +1` (the program with curve level -8), and the planner (as the service runs it: hourly
replans, 36-h horizon, tomorrow's prices from 14:00, write cap 12/day) with the comfort term's
mild tier for 20 -> 19.5 °C at several prices (€/K-h; `steep` = no mild tier, the old planner).

Electricity at the full per-kWh price (spot with VAT + 6.28 c/kWh) over the model's COP at the
flow (cop_at). Starts are a model proxy: the 15-min heat rising through 0.3 kW (on the measured
heat this counts ~2.3/day vs ~1.2 real heating starts, as hot-water runs interrupt heating; the
model has no hot water). Writes: setpoint writes the planner applies.

Result 2026-12-26 (€ at the full price / h < 20 / h < 19.5 / daily swing K / starts/day /
writes/day). Shadow 11-18..12-26: program 49.99/14.2/0/0.77/1.11/0; normal 21-09
53.85/0/0/0.79/1.03/0; curve +1 53.97/0/0/0.78/1.13/0; planner steep 46.35/0/0/0.92/1.05/1.37,
dip 0.4 46.10/1.2/0/0.95/1.05/1.47, 0.15 46.16/6.5/0/0.94/1.00/1.37, 0.05 45.75/19.2/0/0.95/1.00/1.26.
Winter 12-01..02-28: program 231.78/17.2/0/0.96/0.77/0; normal 21-09 244.63/0/0/1.02/0.81/0;
curve +1 245.89/0/0/0.96/0.72/0; steep 213.94/3.8/0/0.88/0.76/0.93, dip 0.4 213.56/15.8/0/0.88/
0.77/0.96, 0.15 213.42/24.8/0/0.89/0.76/0.96, 0.05 212.58/47.0/0/0.89/0.76/0.98. Measured in the
shadow period under the program: 74 h < 20, 14 h < 19.5, swing 1.06, heating 397 kWh / 60.73 €
(the model world is smoother and ~18 % cheaper than the house).

Args: [data dir] [jobs]; jobs like `shadow:program,winter:dip0.15` (default: all). Inputs in the
data dir: prices/np/<date>.json (Nord Pool FI, shadow period), prices/fi.json (Energy-Charts FI,
winter), prom/TempOutdoor_*.json + rad.txt (shadow), hp/tout.txt (hourly pump outdoor) +
rad_winter.txt (winter; fetch_radiation.py).
"""

import bisect
import collections
import dataclasses
import datetime as dt
import glob
import json
import statistics as st
import sys
from multiprocessing import Pool
from zoneinfo import ZoneInfo

HERE = __file__.rsplit("/", 1)[0]
D = sys.argv[1] if len(sys.argv) > 1 else "analysis/data"
sys.path.insert(0, f"{HERE}/../src")
from heatpump_control.controller import build_slots, decide  # noqa: E402
from heatpump_control.model import Curve, House  # noqa: E402
from heatpump_control.planner import Limits  # noqa: E402
from heatpump_control.program import Program  # noqa: E402
from heatpump_control.sources import parse_nord_pool  # noqa: E402

TZ, UTC = ZoneInfo("Europe/Helsinki"), dt.UTC
CURVE, HOUSE = Curve(-9.0, 0.6), House()
LIMITS = Limits(extra_c_kwh=6.28)
WARMUP = dt.timedelta(days=3)
PERIODS = {
    "shadow": (dt.datetime(2026, 11, 18, tzinfo=TZ), dt.datetime(2026, 12, 26, tzinfo=TZ)),
    "winter": (dt.datetime(2025, 12, 1, tzinfo=TZ), dt.datetime(2026, 3, 1, tzinfo=TZ)),
}
START_KW = 0.3


def _hourly(pairs) -> list:
    """Hourly means stamped at the middle of their hour."""
    return sorted((dt.datetime.fromtimestamp(t, UTC) + dt.timedelta(minutes=30), v) for t, v in pairs)


def load(period: str):
    if period == "shadow":
        prices = []
        for f in sorted(glob.glob(f"{D}/prices/np/*.json")):
            body = open(f, "rb").read()
            if body:
                prices += parse_nord_pool(body)
        tout = collections.defaultdict(list)
        for f in sorted(glob.glob(f"{D}/prom/TempOutdoor_*.json")):
            for t, v in json.load(open(f))["data"]["result"][0]["values"]:
                tout[int(t) - int(t) % 3600].append(float(v))
        temps = _hourly((h, st.mean(v)) for h, v in tout.items())
        rad = _hourly((int(a), float(b)) for a, b in (line.split() for line in open(f"{D}/rad.txt")))
    else:
        p = json.load(open(f"{D}/prices/fi.json"))
        prices = [(dt.datetime.fromtimestamp(t, UTC), v) for t, v in zip(p["unix_seconds"], p["price"]) if v is not None]
        temps = _hourly((int(float(a)), float(b)) for a, b in (line.split() for line in open(f"{D}/hp/tout.txt")))
        rad = _hourly((int(a), float(b)) for a, b in (line.split() for line in open(f"{D}/rad_winter.txt")))
    return sorted(dict(prices).items()), temps, rad


class Inputs:
    def __init__(self, period: str):
        self.prices, self.temps, self.rad = load(period)
        self.pt, self.tt, self.rt = [t for t, _ in self.prices], [t for t, _ in self.temps], [t for t, _ in self.rad]

    def slots(self, now: dt.datetime):
        local = now.astimezone(TZ)
        days = 2 if local.hour >= 14 else 1
        end = dt.datetime.combine(local.date() + dt.timedelta(days=days), dt.time(), TZ).astimezone(UTC)
        i, j = bisect.bisect_left(self.pt, now - dt.timedelta(hours=1)), bisect.bisect_left(self.pt, end)
        # 8 h back, so a gap in the weather (the 2026-12-16 outage, 4 h) is bridged linearly.
        a, b = bisect.bisect_left(self.tt, now - dt.timedelta(hours=8)), bisect.bisect_left(self.tt, now + dt.timedelta(hours=38))
        c, e = bisect.bisect_left(self.rt, now - dt.timedelta(hours=8)), bisect.bisect_left(self.rt, now + dt.timedelta(hours=38))
        out = build_slots(now, self.prices[i:j], self.temps[a:b], self.rad[c:e])
        if len(out) < 4:
            raise ValueError(f"no inputs at {now}")
        return out


class World:
    """The house as the refit model sees it."""

    def __init__(self, t_room: float, t_slab: float):
        self.tr, self.ts = t_room, t_slab
        self.eur = self.kwh = 0.0
        self.rooms: list[tuple[dt.date, float]] = []
        self.starts, self.prev_heat = 0, 0.0

    def step(self, slot, setpoint: float, curve: Curve = CURVE) -> None:
        flow = curve.flow_c(setpoint, slot.t_out)
        heat = HOUSE.heat_kw(flow, self.ts)
        kwh = heat * 0.25 / HOUSE.cop_at(flow)
        self.kwh += kwh
        self.eur += kwh * LIMITS.eur_per_kwh(slot.price)
        self.starts += self.prev_heat < START_KW <= heat
        self.prev_heat = heat
        self.tr, self.ts = HOUSE.step(self.tr, self.ts, slot.t_out, slot.radiation, heat, 0.25)
        self.rooms.append((slot.start.astimezone(TZ).date(), self.tr))


def run_program(inp: Inputs, start, end, prog: Program, curve: Curve, world: World) -> World:
    now = start.astimezone(UTC)
    while now < end:
        for s in inp.slots(now)[:4]:
            world.step(s, prog.heat_c if prog.heating(s.start) else prog.idle_c, curve)
        now += dt.timedelta(hours=1)
    return world


def run(job: str):
    period, name = job.split(":")
    inp = Inputs(period)
    start, end = PERIODS[period]
    warm = run_program(inp, start - WARMUP, start, Program(), CURVE, World(21.0, 24.0))
    world = World(warm.tr, warm.ts)
    writes, per_day = 0, collections.Counter()
    if name == "program":
        run_program(inp, start, end, Program(), CURVE, world)
    elif name == "normal21-09":
        run_program(inp, start, end, Program(reduced_from=dt.time(9)), CURVE, world)
    elif name == "curve+1":
        run_program(inp, start, end, Program(), Curve(-8.0, 0.6), world)
    else:
        limits = LIMITS if name == "steep" else dataclasses.replace(LIMITS, dip_penalty_eur_per_k_h=float(name.removeprefix("dip")))
        if name == "steep":
            limits = dataclasses.replace(LIMITS, dip_penalty_eur_per_k_h=LIMITS.comfort_penalty_eur_per_k_h)
        prog, now = Program(), start.astimezone(UTC)
        registers = prog.defaults()
        while now < end:
            slots = inp.slots(now)
            r = decide(slots, world.tr, world.ts, registers, CURVE, HOUSE, limits=limits, program=prog)
            first = [s.start for s in slots[:4]]
            for w in r.setpoints.writes:
                if w.at in first:
                    registers[w.register] = w.value
                    writes += 1
                    per_day[w.at.astimezone(TZ).date()] += 1
            for s, h in zip(slots[:4], r.plan.heating[:4]):
                world.step(s, prog.heat_c if h else prog.idle_c)
            now += dt.timedelta(hours=1)
    return period, name, summary(world, start, end, writes, max(per_day.values(), default=0))


def summary(world: World, start, end, writes: int, max_writes: int) -> dict:
    days = (end - start).total_seconds() / 86400
    rooms = [t for _, t in world.rooms]
    by_day = collections.defaultdict(list)
    for d, t in world.rooms:
        by_day[d].append(t)
    return {
        "eur": round(world.eur, 2), "kwh_el": round(world.kwh),
        "h_below_20": round(sum(t < 20.0 for t in rooms) / 4, 1), "h_below_19_5": round(sum(t < 19.5 for t in rooms) / 4, 1),
        "kh_below_20": round(sum(max(20.0 - t, 0.0) for t in rooms) / 4, 1),
        "swing": round(st.mean(max(v) - min(v) for v in by_day.values()), 2),
        "room_min": round(min(rooms), 2), "room_mean": round(st.mean(rooms), 2),
        "starts_day": round(world.starts / days, 2), "writes_day": round(writes / days, 2), "max_writes_day": max_writes,
    }


ALL = [f"{p}:{n}" for p in ("winter", "shadow") for n in ("steep", "dip0.05", "dip0.15", "dip0.4")]
ALL += [f"{p}:{n}" for p in ("winter", "shadow") for n in ("program", "normal21-09", "curve+1")]

if __name__ == "__main__":
    jobs = sys.argv[2].split(",") if len(sys.argv) > 2 else ALL
    with Pool(4) as pool:
        for period, name, s in pool.imap_unordered(run, jobs):
            print(json.dumps({"period": period, "strategy": name} | s), flush=True)
