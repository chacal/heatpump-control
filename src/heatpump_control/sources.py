"""Inputs from public APIs and Prometheus, over plain HTTP (stdlib only).

- Spot prices: Nord Pool's data portal (the exchange itself; undocumented, no key, open for the
  last ~2 months), €/MWh without VAT, 15-minute. If it fails, porssisahko.net (FI only); if both
  fail, the last good fetch while it still covers the time ahead. Energy-Charts, the source until
  2026-12, was down for days (503) and took every round with it.
- Forecast: the Finnish Meteorological Institute's open data. Temperature from FMI's edited
  forecast (the forecasters' own, shown on ilmatieteenlaitos.fi); global radiation from its
  MEPS model run (2.5 km, ~2 days), since the edited forecast doesn't publish radiation.
- Pump state and history: Prometheus `heatpump_*`, written every ~30 s from vcontrold on the
  pump's Pi.
"""

import json
import logging
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from bisect import bisect_right
from datetime import UTC, date, datetime, timedelta

NORD_POOL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
PORSSISAHKO = "https://api.porssisahko.net/v2/latest-prices.json"
PORSSISAHKO_VAT = 1.255  # porssisahko.net's prices include Finland's VAT (25.5 % since 2024-09)
FMI_WFS = "https://opendata.fmi.fi/wfs"
FMI_EDITED = "fmi::forecast::edited::weather::scandinavia::point::simple"
FMI_MEPS = "fmi::forecast::meps::surface::point::simple"
_BSWFS = "{http://xml.fmi.fi/schema/wfs/2.0}"
TIMEOUT_S = 30

Series = list[tuple[datetime, float]]

log = logging.getLogger("heatpump_control")


def _get(url: str, params: dict) -> bytes:
    req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}", headers={"User-Agent": "heatpump-control"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return r.read()


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def parse_nord_pool(body: bytes, zone: str = "FI") -> Series:
    """An empty body (HTTP 204) is a day not published yet: tomorrow's come ~14:00 Helsinki."""
    if not body.strip():
        return []
    return [(_utc(e["deliveryStart"]), float(e["entryPerArea"][zone])) for e in json.loads(body)["multiAreaEntries"]]


def parse_porssisahko(body: bytes) -> Series:
    """c/kWh incl. VAT to €/MWh without. A negative price is taken as VAT-free (unverified: no
    negative FI slot to compare against Nord Pool yet)."""
    return [
        (_utc(p["startDate"]), float(p["price"]) * 10 / (PORSSISAHKO_VAT if p["price"] > 0 else 1))
        for p in json.loads(body)["prices"]
    ]


def _nord_pool(first: date, last: date, zone: str) -> Series:
    """One request per delivery day (CET), so a Helsinki day's first hour comes with the day before."""
    out: Series = []
    for i in range((last - first).days + 1):
        day = first + timedelta(days=i)
        out += parse_nord_pool(_get(NORD_POOL, {"date": day.isoformat(), "market": "DayAhead", "deliveryArea": zone, "currency": "EUR"}), zone)
    return out


def _porssisahko(first: date, last: date, zone: str) -> Series:
    """Its last ~48 h and tomorrow once published, whatever the days asked for."""
    if zone != "FI":
        raise ValueError(f"porssisahko.net has no zone {zone}")
    return parse_porssisahko(_get(PORSSISAHKO, {}))


_last_good: Series = []


def spot_prices(first: date, last: date, zone: str = "FI", now: datetime | None = None) -> Series:
    """Spot prices (€/MWh, no VAT) for the days `first`..`last`, sorted by start. A source counts
    only if its prices reach past `now`; raises OSError when no source and no kept fetch does."""
    global _last_good
    now = now or datetime.now(UTC)
    errors = []
    for name, fetch in (("Nord Pool", _nord_pool), ("porssisahko.net", _porssisahko)):
        try:
            prices = sorted(fetch(first, last, zone))
        except (OSError, ValueError, KeyError, TypeError) as e:  # URLError and timeouts are OSErrors
            errors.append(f"{name}: {e}")
            continue
        if prices and prices[-1][0] > now:
            if errors:
                log.warning("spot prices from %s (%s)", name, "; ".join(errors))
            _last_good = prices
            return prices
        errors.append(f"{name}: no prices past now")
    if _last_good and _last_good[-1][0] > now:
        log.warning("spot prices from the last good fetch, until %s (%s)", _last_good[-1][0].isoformat(), "; ".join(errors))
        return _last_good
    raise OSError("no spot prices: " + "; ".join(errors))


def parse_fmi(body: bytes) -> dict[str, Series]:
    out: dict[str, Series] = {}
    for el in ET.fromstring(body).iter(f"{_BSWFS}BsWfsElement"):
        value = float(el.findtext(f"{_BSWFS}ParameterValue"))
        if value != value:  # NaN: past the model's horizon
            continue
        at = datetime.fromisoformat(el.findtext(f"{_BSWFS}Time").replace("Z", "+00:00"))
        out.setdefault(el.findtext(f"{_BSWFS}ParameterName"), []).append((at, value))
    return {k: sorted(v) for k, v in out.items()}


def fmi_forecast(latlon: str, end: datetime) -> dict[str, Series]:
    """Hourly `Temperature` (edited) and `RadiationGlobal` (MEPS) up to `end` at "lat,lon"."""
    common = {"service": "WFS", "version": "2.0.0", "request": "getFeature", "latlon": latlon, "timestep": 60,
              "endtime": end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    temps = parse_fmi(_get(FMI_WFS, common | {"storedquery_id": FMI_EDITED, "parameters": "Temperature"}))
    sun = parse_fmi(_get(FMI_WFS, common | {"storedquery_id": FMI_MEPS, "parameters": "RadiationGlobal"}))
    return temps | sun


def step_value(series: Series, at: datetime) -> float | None:
    """The value in effect at `at` (a price): each lasts until the next, the last one as long as
    the step before it. None outside the series."""
    times = [t for t, _ in series]
    i = bisect_right(times, at) - 1
    if i < 0 or (i == len(series) - 1 and (len(series) < 2 or at >= times[-1] + (times[-1] - times[-2]))):
        return None
    return series[i][1]


def interpolate(series: Series, at: datetime) -> float | None:
    """Linear between the neighbouring points (a forecast); None outside the series, except
    that the first point also stands for the hour before it (a forecast starts at the next
    full hour)."""
    times = [t for t, _ in series]
    i = bisect_right(times, at)
    if i == 0:
        return series[0][1] if series and times[0] - at <= timedelta(hours=1) else None
    if i == len(series) and at > times[-1]:
        return None
    if i == len(series):
        return series[-1][1]
    (t0, v0), (t1, v1) = series[i - 1], series[i]
    return v0 + (v1 - v0) * (at - t0) / (t1 - t0)


def prometheus_value(url: str, expr: str) -> float | None:
    d = json.loads(_get(f"{url}/api/v1/query", {"query": expr}))
    result = d["data"]["result"]
    return float(result[0]["value"][1]) if result else None


def prometheus_range(url: str, expr: str, start: datetime, end: datetime, step_s: int) -> Series:
    d = json.loads(_get(f"{url}/api/v1/query_range", {"query": expr, "start": start.timestamp(), "end": end.timestamp(), "step": step_s}))
    result = d["data"]["result"]
    return [(datetime.fromtimestamp(t, UTC), float(v)) for t, v in result[0]["values"]] if result else []


def pump_state(url: str) -> dict:
    """The active settings: room setpoints and heating curve."""
    return {
        "normal_c": prometheus_value(url, "heatpump_RoomTempNormal"),
        "reduced_c": prometheus_value(url, "heatpump_RoomTempReduced"),
        "curve_level": prometheus_value(url, "heatpump_HeatingCurveLevel"),
        "curve_slope": prometheus_value(url, "heatpump_HeatingCurveSlope"),
    }


# The pump's heat output while heating the house (W): on, and the secondary flow below hot-water
# levels (the reading covers hot-water runs too).
HEATING_POWER = "heatpump_HeatPowerHeating * (heatpump_Compressor > bool 0) * (heatpump_SecondaryCircuitFlowTemp < bool 40)"


def heat_history(url: str, now: datetime, hours: int = 48) -> tuple[float | None, Series]:
    """The secondary return temperature `hours` ago (a slab reading when the compressor rests)
    and the pump's heating output (W) every 5 minutes since."""
    start = now - timedelta(hours=hours)
    ret = prometheus_range(url, "heatpump_SecondaryCircuitReturnTemp", start, start + timedelta(minutes=30), 300)
    return (ret[0][1] if ret else None), prometheus_range(url, HEATING_POWER, start, now, 300)
