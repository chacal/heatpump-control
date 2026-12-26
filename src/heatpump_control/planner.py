"""Heating planner: in which hours the setpoint should ask for heat.

Dynamic programming over hourly decisions (the first one runs to the next full hour), each
simulated in 15-minute slots with their own prices. The state is the room (bedroom median) and
slab temperatures on a grid, and whether the previous hour asked for heat. Asking for heat means
the active setpoint holds the heat value, otherwise the idle value; the pump's curve turns that
into heat (model.py), so even "idle" heats on a cold enough day.

An hour costs its electricity at the full per-kWh price (spot with VAT plus `extra_c_kwh`:
margin, transfer and tax) over the COP at that action's flow temperature, so a hotter flow costs
more per kWh of heat; a start costs a penalty (long runs are healthy for
the compressor); the room outside the comfort band costs a steep penalty (a soft bound, so a
house that starts outside the band still gets a plan), except the first `dip_k` below the band
(20 -> 19.5 °C), which costs a milder one: per degree-hour, so a short shallow dip before a short
cold or dear spell can pay off and a long one can't (Jouni, 2026-12-26); below the target a weak one (a
tie-breaker: with flat prices the house stays near the target instead of drifting to the band's
bottom, while a real price spread still moves the heat); a setpoint write costs a small penalty
(EEPROM wear; the caller raises it until the writes fit the daily cap). Heat left in the house
at the end is credited at the mean price of the horizon's last 24 h, so the plan neither drains
nor overfills it. Not the whole horizon's: a dear evening at its start would then make every
cheaper hour after it look worth storing, and the plan would fill the house towards the band's
top, as late as possible (2026-11-28).
"""

from dataclasses import dataclass
from datetime import datetime

from heatpump_control.model import Curve, House

SLOT_H = 0.25


@dataclass(frozen=True)
class Slot:
    start: datetime  # timezone-aware
    price: float  # spot, €/MWh without VAT
    t_out: float  # °C
    radiation: float  # global radiation, W/m²


@dataclass(frozen=True)
class Limits:
    band_c: tuple[float, float] = (20.0, 22.0)
    start_penalty_eur: float = 0.05
    write_penalty_eur: float = 0.02
    comfort_penalty_eur_per_k_h: float = 1.0
    # The first dip_k below the band costs dip_penalty_eur_per_k_h instead; below that the steep
    # penalty again. 0.4 from analysis/closed_loop.py (2026-12-26): the mildest price that keeps
    # the hours below 20 under the program's in both periods; a dip buys only ~3 c per hour.
    dip_k: float = 0.5
    dip_penalty_eur_per_k_h: float = 0.4
    target_c: float = 21.0
    target_penalty_eur_per_k_h: float = 0.01
    vat: float = 0.255
    extra_c_kwh: float = 0.0  # per-kWh costs on top of spot (margin, transfer, tax), c/kWh incl. VAT
    room_grid_k: float = 0.05
    slab_grid_k: float = 0.5
    slab_range_c: tuple[float, float] = (16.0, 36.0)

    def eur_per_kwh(self, spot_eur_mwh: float) -> float:
        """The full electricity price: spot with VAT plus the per-kWh extras."""
        return spot_eur_mwh / 1000 * (1 + self.vat) + self.extra_c_kwh / 100


@dataclass(frozen=True)
class Plan:
    heating: list[bool]  # per slot
    t_room: list[float]  # predicted bedroom median at the end of each slot
    t_slab: list[float]
    cost_eur: float  # electricity at the full per-kWh price, no penalties
    starts: int


def hour_blocks(slots: list[Slot]) -> list[range]:
    """Slot ranges of the decisions: up to the next full hour, then whole hours."""
    out, i = [], 0
    while i < len(slots):
        j = i + 1
        while j < len(slots) and slots[j].start.minute != 0:
            j += 1
        out.append(range(i, j))
        i = j
    return out


class _Sim:
    """15-minute steps of the house, with the per-slot inputs precomputed."""

    def __init__(self, slots, house: House, curve: Curve, setpoints: tuple[float, float], limits: Limits):
        self.h, self.limits = house, limits
        self.flow = [[curve.flow_c(setpoints[a], s.t_out) for s in slots] for a in (0, 1)]
        self.eur_per_kwh = [limits.eur_per_kwh(s.price) for s in slots]
        # Electricity per kWh of heat, per action: the COP falls as the flow rises.
        self.eur_per_kwh_heat = [[p / house.cop_at(f) for p, f in zip(self.eur_per_kwh, self.flow[a])] for a in (0, 1)]
        self.gains = [house.free_gain_kw + house.sun_aperture_m2 * s.radiation / 1000 for s in slots]
        self.t_out = [s.t_out for s in slots]

    def comfort(self, t: float) -> float:
        lim = self.limits
        under = max(lim.band_c[0] - t, 0.0)
        dip = min(under, lim.dip_k)
        steep = under - dip + max(t - lim.band_c[1], 0.0)
        below = max(lim.target_c - t, 0.0)
        return (steep * lim.comfort_penalty_eur_per_k_h + dip * lim.dip_penalty_eur_per_k_h + below * lim.target_penalty_eur_per_k_h) * SLOT_H

    def run(self, idx: range, a: int, tr: float, ts: float, trace: list | None = None) -> tuple[float, float, float, float]:
        """(electricity €, penalties €, room, slab) after the slots `idx` with action `a`."""
        h = self.h
        k_sr, ua, cs, cr = h.slab_room_kw_per_k, h.ua_kw_per_k, h.slab_kwh_per_k, h.room_kwh_per_k
        k_line, off, k_ramp, x_ramp = h.heat_kw_per_k, h.heat_offset_kw, h.heat_ramp_kw_per_k, h.heat_ramp_from_k  # House.heat_kw, inlined
        eur = pen = 0.0
        flow, price = self.flow[a], self.eur_per_kwh_heat[a]
        for i in idx:
            x = flow[i] - ts
            heat = min(h.heat_max_kw, max(0.0, min(k_line * x + off, k_ramp * (x - x_ramp))))
            eur += heat * SLOT_H * price[i]
            q = k_sr * (ts - tr)
            ts += (heat - q) * SLOT_H / cs
            tr += (q + self.gains[i] - ua * (tr - self.t_out[i])) * SLOT_H / cr
            pen += self.comfort(tr)
            if trace is not None:
                trace.append((tr, ts))
        return eur, pen, tr, ts


TERMINAL_SLOTS = round(24 / SLOT_H)


def mean_eur_per_kwh_heat(slots: list[Slot], house: House, curve: Curve, heat_c: float, limits: Limits) -> float:
    """What heat left in the house is worth: what it would cost to make, on average over the
    horizon's last 24 h, with the setpoint at its heat value."""
    costs = [limits.eur_per_kwh(s.price) / house.cop_at(curve.flow_c(heat_c, s.t_out)) for s in slots[-TERMINAL_SLOTS:]]
    return sum(costs) / max(len(costs), 1)


def simulate(
    slots: list[Slot],
    t_room: float,
    t_slab: float,
    heating: list[bool],
    house: House = House(),
    curve: Curve = Curve(),
    setpoints: tuple[float, float] = (18.0, 23.0),
    limits: Limits = Limits(),
    heating_now: bool = True,
) -> Plan:
    sim, trace, cost, starts, prev = _Sim(slots, house, curve, setpoints, limits), [], 0.0, 0, heating_now
    tr, ts = t_room, t_slab
    for i, a in enumerate(heating):
        eur, _, tr, ts = sim.run(range(i, i + 1), int(a), tr, ts, trace)
        cost += eur
        starts += a and not prev
        prev = a
    return Plan(list(heating), [r for r, _ in trace], [s for _, s in trace], cost, starts)


def plan(
    slots: list[Slot],
    t_room: float,
    t_slab: float,
    heating_now: bool,
    house: House = House(),
    curve: Curve = Curve(),
    setpoints: tuple[float, float] = (18.0, 23.0),
    limits: Limits = Limits(),
    register_heats: list[bool | None] | None = None,
) -> Plan:
    """Plans `slots` from the room and slab temperatures. `setpoints` are the (idle, heat) values
    of the active setpoint. `register_heats` marks the slots where the time program makes
    another setpoint active: whether that setpoint then asks for heat (None inside a segment,
    where a write is any change from the previous hour)."""
    marks = register_heats or [None] * len(slots)
    sim = _Sim(slots, house, curve, setpoints, limits)
    blocks = hour_blocks(slots)
    r_lo, r_step = limits.band_c[0] - 1.5, limits.room_grid_k
    s_lo, s_step = limits.slab_range_c[0], limits.slab_grid_k
    nr = round((limits.band_c[1] + 1.0 - r_lo) / r_step) + 1
    ns = round((limits.slab_range_c[1] - s_lo) / s_step) + 1
    rooms = [r_lo + i * r_step for i in range(nr)]
    slabs = [s_lo + j * s_step for j in range(ns)]

    def interp(v: list[list[float]], tr: float, ts: float) -> float:
        x = min(max((tr - r_lo) / r_step, 0.0), nr - 1.0)
        y = min(max((ts - s_lo) / s_step, 0.0), ns - 1.0)
        i, j = min(int(x), nr - 2), min(int(y), ns - 2)
        fx, fy = x - i, y - j
        a, b = v[i], v[i + 1]
        return (a[j] * (1 - fy) + a[j + 1] * fy) * (1 - fx) + (b[j] * (1 - fy) + b[j + 1] * fy) * fx

    def switch(b: int, a: int, h: int) -> float:
        mark = marks[blocks[b].start]
        held = h if mark is None else int(mark)
        return (limits.start_penalty_eur if a and not h else 0.0) + (limits.write_penalty_eur if a != held else 0.0)

    # Heat left in the house at the end, valued at the mean price of the horizon's last 24 h.
    mean = mean_eur_per_kwh_heat(slots, house, curve, setpoints[1], limits)
    lo = limits.band_c[0]
    terminal = [[(house.room_kwh_per_k * (lo - r) + house.slab_kwh_per_k * (lo - s)) * mean for s in slabs] for r in rooms]

    # values[b][h]: cost from the start of decision b onwards, h = the previous decision.
    values: list = [None] * len(blocks) + [[terminal, terminal]]
    for b in range(len(blocks) - 1, -1, -1):
        nxt = values[b + 1]
        outcome = [[[0.0] * ns for _ in range(nr)] for _ in (0, 1)]
        for a in (0, 1):
            for i, tr in enumerate(rooms):
                row = outcome[a][i]
                for j, ts in enumerate(slabs):
                    eur, pen, tr2, ts2 = sim.run(blocks[b], a, tr, ts)
                    row[j] = eur + pen + interp(nxt[a], tr2, ts2)
        values[b] = [
            [[min(outcome[a][i][j] + switch(b, a, h) for a in (0, 1)) for j in range(ns)] for i in range(nr)]
            for h in (0, 1)
        ]

    heating, tr, ts, h = [], t_room, t_slab, int(heating_now)
    for b, idx in enumerate(blocks):
        best = None
        for a in (0, 1):
            eur, pen, tr2, ts2 = sim.run(idx, a, tr, ts)
            c = eur + pen + switch(b, a, h) + interp(values[b + 1][a], tr2, ts2)
            if best is None or c < best[0]:
                best = (c, a, tr2, ts2)
        _, h, tr, ts = best
        heating += [bool(h)] * len(idx)
    return simulate(slots, t_room, t_slab, heating, house, curve, setpoints, limits, heating_now)
