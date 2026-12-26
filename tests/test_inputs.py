import json
from datetime import UTC, datetime, timedelta

from heatpump_control.controller import build_slots
from heatpump_control.rooms import Rooms
import pytest

from heatpump_control import sources
from heatpump_control.sources import interpolate, step_value, parse_fmi, parse_nord_pool, parse_porssisahko

NOW = datetime(2026, 11, 15, 8, 0, tzinfo=UTC)


def line(sensor, temp, at=NOW):
    ts = at.isoformat().replace("+00:00", "Z")
    return json.dumps({"topic": f"/sensor/{sensor}/m/state", "payload": {"instance": sensor, "temperature": temp, "ts": ts}})


def test_bedroom_median_drops_bad_stale_and_other_sensors():
    rooms = Rooms()
    for l in [
        line("S202", 21.0),
        line("S203", 20.0),
        line("S204", 0.8),  # dying battery
        line("S211", 22.0, NOW - timedelta(minutes=10)),  # stale
        line("S205", 25.0),  # living room: not a bedroom
    ]:
        rooms.update_archive_line(l)
    assert rooms.fresh(NOW) == {"S202": 21.0, "S203": 20.0}
    assert rooms.median(NOW) == 20.5


def test_no_fresh_readings():
    assert Rooms().median(NOW) is None


NP_DAY = json.dumps({"multiAreaEntries": [
    {"deliveryStart": "2026-11-15T07:45:00Z", "entryPerArea": {"FI": 17.68}},
    {"deliveryStart": "2026-11-15T08:00:00Z", "entryPerArea": {"FI": -1.5}},
    {"deliveryStart": "2026-11-15T08:15:00Z", "entryPerArea": {"FI": 20.0}},
]}).encode()
PS = json.dumps({"prices": [
    {"price": 2.219, "startDate": "2026-11-15T08:15:00.000Z"},
    {"price": -0.3, "startDate": "2026-11-15T08:00:00.000Z"},
]}).encode()


def test_parse_nord_pool():
    assert parse_nord_pool(NP_DAY)[1] == (datetime(2026, 11, 15, 8, 0, tzinfo=UTC), -1.5)
    assert parse_nord_pool(b"") == []  # 204: not published yet


def test_parse_porssisahko_takes_off_vat_from_positive_prices():
    (t1, p1), (t2, p2) = parse_porssisahko(PS)
    assert t1 == datetime(2026, 11, 15, 8, 15, tzinfo=UTC) and p1 == pytest.approx(17.68, abs=0.01)
    assert t2 == datetime(2026, 11, 15, 8, 0, tzinfo=UTC) and p2 == pytest.approx(-3.0)


def fake_get(responses):
    """`_get` answering each URL from `responses`: bytes, or an exception to raise."""
    def get(url, params):
        r = responses[url]
        if isinstance(r, Exception):
            raise r
        return r(params) if callable(r) else r
    return get


@pytest.fixture(autouse=True)
def no_kept_prices(monkeypatch):
    monkeypatch.setattr(sources, "_last_good", [])


DAY = NOW.date()


def test_spot_prices_from_nord_pool_skips_unpublished_days(monkeypatch):
    np = lambda params: NP_DAY if params["date"] == DAY.isoformat() else b""
    monkeypatch.setattr(sources, "_get", fake_get({sources.NORD_POOL: np}))
    assert [p for _, p in sources.spot_prices(DAY, DAY + timedelta(days=1), now=NOW)] == [17.68, -1.5, 20.0]


def test_spot_prices_fall_back_to_porssisahko(monkeypatch):
    monkeypatch.setattr(sources, "_get", fake_get({sources.NORD_POOL: OSError("HTTP Error 503"), sources.PORSSISAHKO: PS}))
    prices = sources.spot_prices(DAY, DAY, now=NOW)
    assert [t for t, _ in prices] == sorted(t for t, _ in prices) and len(prices) == 2


def test_spot_prices_from_the_kept_fetch_while_it_reaches_past_now(monkeypatch):
    monkeypatch.setattr(sources, "_get", fake_get({sources.NORD_POOL: NP_DAY}))
    kept = sources.spot_prices(DAY, DAY, now=NOW)
    monkeypatch.setattr(sources, "_get", fake_get({sources.NORD_POOL: TimeoutError("timed out"), sources.PORSSISAHKO: b"<html>"}))
    assert sources.spot_prices(DAY, DAY, now=NOW) == kept
    with pytest.raises(OSError, match="Nord Pool: timed out; porssisahko.net"):
        sources.spot_prices(DAY, DAY, now=NOW + timedelta(hours=1))


def test_spot_prices_that_end_before_now_dont_count(monkeypatch):
    monkeypatch.setattr(sources, "_get", fake_get({sources.NORD_POOL: NP_DAY, sources.PORSSISAHKO: PS}))
    with pytest.raises(OSError, match="no prices past now"):
        sources.spot_prices(DAY, DAY, now=NOW + timedelta(hours=2))


FMI = b"""<?xml version="1.0" encoding="UTF-8"?>
<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0" xmlns:BsWfs="http://xml.fmi.fi/schema/wfs/2.0">
  <wfs:member><BsWfs:BsWfsElement>
    <BsWfs:Time>2026-11-15T09:00:00Z</BsWfs:Time><BsWfs:ParameterName>Temperature</BsWfs:ParameterName>
    <BsWfs:ParameterValue>7.7</BsWfs:ParameterValue></BsWfs:BsWfsElement></wfs:member>
  <wfs:member><BsWfs:BsWfsElement>
    <BsWfs:Time>2026-11-15T09:00:00Z</BsWfs:Time><BsWfs:ParameterName>RadiationGlobal</BsWfs:ParameterName>
    <BsWfs:ParameterValue>NaN</BsWfs:ParameterValue></BsWfs:BsWfsElement></wfs:member>
</wfs:FeatureCollection>"""


def test_parse_fmi_drops_nan():
    assert parse_fmi(FMI) == {"Temperature": [(datetime(2026, 11, 15, 9, tzinfo=UTC), 7.7)]}


def test_series_lookups():
    s = [(NOW, 0.0), (NOW + timedelta(hours=1), 4.0)]
    assert interpolate(s, NOW + timedelta(minutes=15)) == 1.0
    assert interpolate(s, NOW - timedelta(minutes=45)) == 0.0
    assert interpolate(s, NOW - timedelta(minutes=61)) is None
    assert step_value(s, NOW + timedelta(minutes=30)) == 0.0
    assert step_value(s, NOW + timedelta(minutes=90)) == 4.0
    assert step_value(s, NOW + timedelta(hours=2)) is None
    assert step_value(s, NOW - timedelta(minutes=1)) is None


def test_slots_stop_where_prices_end():
    prices = [(NOW + timedelta(minutes=15 * i), 50.0) for i in range(8)]
    temps = [(NOW + timedelta(hours=h), -3.0) for h in range(48)]
    slots = build_slots(NOW + timedelta(minutes=7), prices, temps, [])
    assert len(slots) == 8 and slots[0].start == NOW and slots[0].radiation == 0.0
