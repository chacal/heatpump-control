from datetime import UTC, datetime, timedelta

from heatpump_control.controller import decide
from heatpump_control.model import Curve, House, observe_slab
from heatpump_control.planner import Limits, Slot, _Sim, hour_blocks, plan, simulate
from heatpump_control.program import Program, setpoint_writes

T0 = datetime(2026, 1, 14, 22, 0, tzinfo=UTC)  # midnight in Helsinki


def slots(prices, t_out=0.0, radiation=0.0, start=T0):
    return [Slot(start + timedelta(minutes=15 * i), p, t_out, radiation) for i, p in enumerate(prices)]


def hourly(prices, **kw):
    return slots([p for p in prices for _ in range(4)], **kw)


def test_curve_matches_the_formula():
    # 23 °C setpoint, level -9, slope 0.6 at +5 °C outdoors: ~26.3 °C flow (DEV-1 hand check).
    assert abs(Curve(-9, 0.6).flow_c(23, 5) - 26.3) < 0.1
    assert Curve(-9, 0.6).flow_c(18, 5) < Curve(-9, 0.6).flow_c(23, 5)


def test_idle_setpoint_gives_no_heat_on_a_mild_day_with_a_warm_slab():
    house, curve = House(), Curve()
    assert house.heat_kw(curve.flow_c(18, 5), 24.0) == 0.0
    assert house.heat_kw(curve.flow_c(23, 5), 24.0) > 1.0


def test_reduced_on_a_cold_day_heats_little_normal_heats_hard():
    # Shadow period 2026-11-16..12-26 at -4..-1 °C: Reduced 0.6 kW, Normal 5.4 kW (pump's reading).
    house, curve = House(), Curve()
    assert house.heat_kw(curve.flow_c(18, -3), 22.5) < 1.0
    assert house.heat_kw(curve.flow_c(23, -3), 22.5) > 5.0


def test_planner_heat_matches_the_model():
    house, curve = House(), Curve()
    s = slots([50.0] * 8, t_out=-3.0)
    p = simulate(s, 20.5, 22.5, [False] * 4 + [True] * 4, house, curve)
    tr, ts = 20.5, 22.5
    for i, sp in enumerate([18.0] * 4 + [23.0] * 4):
        tr, ts = house.step(tr, ts, -3.0, 0.0, house.heat_kw(curve.flow_c(sp, -3.0), ts), 0.25)
        assert abs(p.t_room[i] - tr) < 1e-9 and abs(p.t_slab[i] - ts) < 1e-9


def test_house_cools_without_heat_and_warms_with_it():
    house = House()
    assert house.step(21.0, 24.0, -10.0, 0.0, 0.0, 1.0)[1] < 24.0
    assert house.step(21.0, 24.0, -10.0, 0.0, 5.0, 1.0)[1] > 24.0


def test_observed_slab_forgets_its_start():
    a = observe_slab(20.0, [2.0] * 576, 21.0, 5 / 60)
    b = observe_slab(30.0, [2.0] * 576, 21.0, 5 / 60)
    assert abs(a - b) < 0.2
    assert abs(a - (21.0 + 2.0 / House().slab_room_kw_per_k)) < 0.2  # steady state


def test_hour_blocks_align_to_the_clock():
    s = slots([1.0] * 10, start=T0 + timedelta(minutes=30))
    assert [len(b) for b in hour_blocks(s)] == [2, 4, 4]


def test_heats_in_the_cheap_hours():
    # 18 h: 6 cheap, 6 expensive, 6 cheap.
    p = plan(hourly([20.0] * 6 + [300.0] * 6 + [20.0] * 6), 21.0, 25.0, False)
    expensive = p.heating[24:48]
    assert sum(expensive) <= 4  # at most one hour
    assert any(p.heating[:24])
    assert min(p.t_room) >= 20.0 - 0.05


def test_stays_in_band_when_prices_are_flat():
    p = plan(hourly([100.0] * 24), 20.8, 24.0, False)
    assert all(19.95 <= t <= 22.05 for t in p.t_room)


def test_the_first_half_degree_below_the_band_costs_the_mild_tier():
    lim = Limits(band_c=(20.0, 22.0), comfort_penalty_eur_per_k_h=1.0, dip_k=0.5, dip_penalty_eur_per_k_h=0.2, target_penalty_eur_per_k_h=0.0)
    sim = _Sim(slots([1.0]), House(), Curve(), (18.0, 23.0), lim)
    assert sim.comfort(20.5) == 0.0
    assert abs(sim.comfort(19.8) - 0.2 * 0.2 * 0.25) < 1e-12  # degree-hours: K x €/K-h x 0.25 h
    assert abs(sim.comfort(19.3) - (0.5 * 0.2 + 0.2 * 1.0) * 0.25) < 1e-12
    assert abs(sim.comfort(22.3) - 0.3 * 1.0 * 0.25) < 1e-12


def test_mild_tier_skips_a_short_dear_spell_but_not_below_its_floor():
    # -8 °C, the bedrooms at 20.2, a 4-h price spike: the steep penalty heats through it, the
    # mild tier lets the bedrooms dip and stays above 19.5.
    prices = hourly([30.0] + [400.0] * 4 + [30.0] * 19, t_out=-8.0)
    steep = plan(prices, 20.2, 22.0, True, limits=Limits(dip_penalty_eur_per_k_h=1.0))
    mild = plan(prices, 20.2, 22.0, True, limits=Limits(dip_penalty_eur_per_k_h=0.15))
    assert sum(steep.heating[4:20]) > 0 and sum(mild.heating[4:20]) == 0
    assert min(mild.t_room) < min(steep.t_room) and min(mild.t_room) >= 19.5
    assert mild.cost_eur < steep.cost_eur


def test_mild_tier_does_not_dip_without_a_price_reason():
    p = plan(hourly([100.0] * 24, t_out=-8.0), 20.3, 23.0, True, limits=Limits(dip_penalty_eur_per_k_h=0.15))
    assert min(p.t_room) >= 19.95


def test_recovers_from_below_band():
    p = plan(hourly([100.0] * 8), 19.0, 21.0, False)
    assert p.heating[0]
    assert p.t_room[-1] > 19.0


def test_simulate_counts_starts():
    s = slots([1.0] * 6)
    p = simulate(s, 21.0, 25.0, [True, False, False, True, True, False], heating_now=False)
    assert p.starts == 2


def test_writes_only_where_plan_departs_from_the_program():
    program = Program()
    starts = [T0 + timedelta(hours=h) for h in range(24)]  # 00..23 Helsinki
    following = [program.heating(t) for t in starts]
    assert setpoint_writes(starts, following, program).writes == []
    departs = list(following)
    departs[13] = departs[14] = True  # heat 13-15 in the Reduced hours
    writes = setpoint_writes(starts, departs, program).writes
    assert [(w.register, w.value) for w in writes] == [("reduced", 23.0), ("reduced", 18.0)]


def test_decide_keeps_writes_under_the_cap():
    # Prices that flip every hour tempt the planner into many switches.
    r = decide(hourly([20.0, 300.0] * 12), 21.0, 25.0, None, write_cap=4)
    assert not r.over_write_cap
    assert max(r.setpoints.per_day().values(), default=0) <= 4
    assert r.savings_eur > -0.5


def test_heat_costs_more_per_kwh_at_a_hotter_flow():
    house, curve, lim = House(), Curve(), Limits(extra_c_kwh=6.0)
    assert lim.eur_per_kwh(100.0) == 100 / 1000 * 1.255 + 0.06
    assert house.cop_at(curve.flow_c(23, -10)) < house.cop_at(curve.flow_c(18, -10))
    assert abs(house.cop_at(28.3) - 5.65) < 1e-9 and house.cop_at(80) == 1.5
    # One hour of heat on a cold day: electricity = heat / COP at the 23 °C flow, full price.
    s = hourly([100.0], t_out=-10.0)
    p = simulate(s, 21.0, 24.0, [True] * 4, house, curve, (18.0, 23.0), lim)
    heat = house.heat_kw(curve.flow_c(23, -10), 24.0)
    assert 0.9 < p.cost_eur / (heat * lim.eur_per_kwh(100.0) / house.cop_at(curve.flow_c(23, -10))) < 1.1


def test_a_dear_evening_does_not_make_the_next_day_worth_storing():
    # 2026-11-28 15:00 round: a dear evening, then a flat next day whose cheapest stretch is
    # the night. Credited at the whole horizon's mean, the evening made every hour of the next
    # day look worth storing: the plan skipped the night and heated from 07 to the end.
    lim = Limits(extra_c_kwh=6.28)
    s = hourly([80.0] * 2 + [140.0] * 6 + [90.0] * 2 + [50.0] * 6 + [55.0] * 18, t_out=-1.0, start=T0 - timedelta(hours=9))
    p = plan(s, 20.84, 22.6, True, limits=lim)
    night = p.heating[40:64]  # 01-07 local
    last6 = p.heating[-24:]
    assert sum(night) > sum(last6)
    assert p.t_room[-1] < 21.0
