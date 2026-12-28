"""Daily updater for the Loveland Pass snow and avalanche tracker.

Adds the latest complete days (America/Denver) to data.json:
  - Loveland Basin SNOTEL (NRCS 602:CO:SNTL, 11,400 ft / 3,475 m): snow depth, snow water equivalent, daily
    precipitation, temperature and snow density, from the NRCS AWDB REST API (no key needed), converted to metric.
  - Arapahoe Basin summit wind station (CAABT, 3,798 m / 12,460 ft): daily average wind, peak gust and speed-weighted
    direction from hourly readings, from the Colorado Avalanche Information Center (CAIC) weather station API.
  - Arapahoe Basin Pali station (CAABP, 3,633 m): snow surface temperature worked out from its outgoing longwave
    radiation, and dew point (CAIC API). Before CAABP reports (or when it is out), the dew point comes from CAABT.
  - Reported avalanches in a box around Loveland Pass, Loveland ski area and A-Basin, from the CAIC avalanche
    observations API. Past seasons go to avalanches_history.json (written once, and refreshed each October).
  - Daily avalanche danger above, near and below treeline from the CAIC forecast for the zone that holds Loveland Pass.
  - A near-surface faceting model (hourly heat flow through the snowpack) driven by the surface temperature.

Run by .github/workflows/update.yml every morning (Mountain time).
Safety: the script only appends contiguous days, refreshes the SNOTEL values for the last few days (NRCS sometimes revises
them), and never invents numbers: anything it can't get is left empty and retried on later runs.
"""
import datetime as dt
import html
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

DEN = ZoneInfo("America/Denver")
UA = "Loveland-Snow tracker (github.com/bensontopher/Loveland-Snow)"
DATA = "data.json"
HIST = "avalanches_history.json"
SEASON_START = "2026-10-01"
AWDB = ("https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data?stationTriplets={t}"
        "&elements=WTEQ,SNWD,PRCP,TAVG,TMAX,TMIN,SNDN&duration=DAILY"
        "&beginDate={b}&endDate={e}&periodRef=END")
CAIC_API = "https://api.avalanche.state.co.us/api/v2"
CAIC_SITE = "https://avalanche.state.co.us"
WIND_STN = "CAABT"   # Arapahoe Basin summit
SFC_STN = "CAABP"    # Arapahoe Basin Pali (longwave radiometer)
LOVELAND_PASS = (-105.8786, 39.6636)  # lon, lat: picks the CAIC forecast zone
BOX = dict(lat0=39.60, lat1=39.73, lon0=-105.98, lon1=-105.80)  # reported avalanches: Loveland Pass corridor
SIGMA = 5.670374e-8
EMISSIVITY = 0.99
FILL_DAYS = 150   # how far back station gaps are retried
SFC_START = dt.date(2026, 12, 17)  # A-Basin Pali longwave record starts
NSF_VERSION = 2   # bump to rerun the near-surface model from the season start


def fetch(url, tries=3, accept=None, timeout=90):
    last = None
    for i in range(tries):
        try:
            h = {"User-Agent": UA}
            if accept:
                h["Accept"] = accept
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"Could not fetch {url}: {last}")


def r1(x):
    return None if x is None else round(x, 1)


def f_to_c(f):
    return None if f is None else round((f - 32) * 5 / 9, 1)


# ---------- Loveland Basin SNOTEL (NRCS) ----------
LB_TRIPLET = "602:CO:SNTL"   # Loveland Basin, 3,475 m / 11,400 ft
GP_TRIPLET = "505:CO:SNTL"   # Grizzly Peak, 3,386 m / 11,110 ft


def snotel(begin, end, triplet=LB_TRIPLET, p="lb"):
    j = json.loads(fetch(AWDB.format(t=triplet, b=begin, e=end)))
    if not j or "data" not in j[0]:
        raise RuntimeError("NRCS answer has no data")
    el = {}
    for e in j[0]["data"]:
        code = e["stationElement"]["elementCode"]
        unit = e["stationElement"].get("storedUnitCode")
        el[code] = ({v["date"][:10]: v.get("value") for v in e.get("values", [])}, unit)
    exp = {"SNWD": "in", "WTEQ": "in", "PRCP": "in", "TAVG": "degF", "TMAX": "degF", "TMIN": "degF"}
    for c, u in exp.items():
        if c in el and el[c][1] != u:
            raise RuntimeError(f"NRCS unit for {c} is {el[c][1]}, expected {u}")
    out, days = {}, set()
    for c in el:
        days |= set(el[c][0])
    for d in days:
        g = lambda c: el.get(c, ({}, None))[0].get(d)
        sn, sw, pr = g("SNWD"), g("WTEQ"), g("PRCP")
        out[d] = {
            p + "_depth_cm": None if sn is None else round(sn * 2.54, 1),
            p + "_swe_mm": None if sw is None else round(sw * 25.4, 1),
            p + "_prcp_mm": None if pr is None else round(pr * 25.4, 1),
            p + "_tavg_c": f_to_c(g("TAVG")), p + "_tmax_c": f_to_c(g("TMAX")), p + "_tmin_c": f_to_c(g("TMIN")),
            p + "_density_pct": g("SNDN"),
        }
    return out


# ---------- CAIC weather stations (hourly) ----------
_HOURLY = {}  # (station, local date) -> list of measurement dicts


def _val(m, k):
    v = (m.get(k) or {}).get("value") if isinstance(m.get(k), dict) else None
    return None if v is None else float(v)


def load_hourly(stn, d0, d1):
    """Cache hourly measurements for local days d0..d1 (inclusive), in week-long requests."""
    d = d0
    while d <= d1:
        e = min(d1, d + dt.timedelta(days=6))
        if all((stn, d + dt.timedelta(days=i)) in _HOURLY for i in range((e - d).days + 1)):
            d = e + dt.timedelta(days=1)
            continue
        a = dt.datetime.combine(d, dt.time(0), DEN).astimezone(dt.timezone.utc)
        b = dt.datetime.combine(e + dt.timedelta(days=1), dt.time(0), DEN).astimezone(dt.timezone.utc)
        f = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        url = f"{CAIC_API}/weather_stations/{stn}/measurements?measured_after={f(a)}&measured_before={f(b)}&units=metric"
        try:
            ms = json.loads(fetch(url))
        except Exception as ex:
            print(f"{stn} {d}..{e}: CAIC station data not reachable ({ex})")
            ms = None
        if isinstance(ms, list):
            for i in range((e - d).days + 1):
                _HOURLY[(stn, d + dt.timedelta(days=i))] = []
            for m in ms:
                t = dt.datetime.fromisoformat(m["measured_at"].replace("Z", "+00:00")).astimezone(DEN)
                if (stn, t.date()) in _HOURLY:
                    m["_hour"] = t.hour
                    _HOURLY[(stn, t.date())].append(m)
        d = e + dt.timedelta(days=1)


def hourly(stn, day):
    load_hourly(stn, day, day)
    return _HOURLY.get((stn, day))


def wind_day(day):
    ms = hourly(WIND_STN, day)
    if not ms:
        return None
    for m in ms:
        u = (m.get("wind_speed_avg") or {}).get("units")
        if u not in (None, "km/h"):
            raise RuntimeError(f"CAIC wind unit changed: {u}")
    sp = [(_val(m, "wind_speed_avg"), _val(m, "wind_speed_gust"), _val(m, "wind_dir_avg")) for m in ms]
    s = [x for x, g, d in sp if x is not None and 0 <= x < 300]
    if len(s) < 12:
        return None
    gs = [g for x, g, d in sp if g is not None and 0 <= g < 400]
    u = v = 0.0
    for x, g, d in sp:
        if x is not None and d is not None:
            u += x * math.sin(math.radians(d))
            v += x * math.cos(math.radians(d))
    return dict(abt_wind_kmh=r1(sum(s) / len(s)), abt_gust_kmh=r1(max(gs)) if gs else None,
                abt_wdir_deg=float(round((math.degrees(math.atan2(u, v)) + 360) % 360)) if (u or v) else None,
                abt_hours=float(len(s)), abt_src="CAIC")


def lw_to_sfc(lw):
    if lw is None or lw < 100 or lw > 500:
        return None
    return (lw / (EMISSIVITY * SIGMA)) ** 0.25 - 273.15


def surface_hours(day):
    """Hourly (dew, sfc, air, hour) for the near-surface model: CAABP surface temp from longwave, else CAABT air/dew."""
    out = {}
    for m in hourly(WIND_STN, day) or []:
        out[m["_hour"]] = (_val(m, "dew_point"), None, _val(m, "air_temp"), m["_hour"])
    for m in (hourly(SFC_STN, day) if day >= SFC_START else None) or []:
        s = lw_to_sfc(_val(m, "longwave_out"))
        dew, air = _val(m, "dew_point"), _val(m, "air_temp")
        old = out.get(m["_hour"], (None, None, None, m["_hour"]))
        out[m["_hour"]] = (dew if dew is not None else old[0], s, air if air is not None else old[2], m["_hour"])
    return list(out.values())


def surface_day(day):
    hs = surface_hours(day)
    sfc = [h[1] for h in hs if h[1] is not None]
    dew = [h[0] for h in hs if h[0] is not None and -60 < h[0] < 30]
    o = {}
    if len(sfc) >= 18:
        o["sfc_min_c"] = r1(min(sfc))
    if len(dew) >= 8:
        o["td_min_c"] = r1(min(dew))
    return o or None


# ---------- Near-surface faceting model ----------
# The bulk faceting index spreads the cold evenly through the whole snowpack, so it misses the strong gradients that build
# in the top few centimetres on clear, cold nights. This model works out the temperature in each centimetre of the
# snowpack hour by hour: 1-D heat conduction (implicit, 1 cm layers, 10-minute steps) driven at the top by the measured
# snow surface temperature at the A-Basin Pali station, from its outgoing longwave radiation (capped at 0 C), with the
# ground at 0 C. Depth and snow water come from the Loveland Basin SNOTEL; a rise in depth is added on top as new snow with its own density, and settling compresses all layers. Thermal
# conductivity from density after Sturm et al. (1997). Each hour the gradient over the top 10 cm is compared with the same
# temperature-dependent critical gradient as the bulk index (1 C per 10 cm at 0 C, plus 1 for every 5 C colder).
# Hours with no surface reading are estimated from air temperature and dew point (A-Basin Pali, or the A-Basin summit).
# A day with 5 cm or more of new snow buries the surface; if the surface had 12 or more faceting hours since the last
# such snowfall, it is recorded as a buried faceted layer.
NSF_C_ICE = 2090.0
NSF_BURY_CM = 5.0
NSF_MIN_HOURS = 12


def nsf_k(rho):
    r = rho / 1000.0
    return 0.023 + 0.234 * r if r < 0.156 else 0.138 - 1.01 * r + 3.233 * r * r


def nsf_crit(tm):
    return 1 - min(tm, 0.0) / 5.0


def nsf_est_sfc(air, dew, hour):
    night = 1.0 if (hour >= 18 or hour <= 7) else 0.0
    return -1.96 + 0.55 * dew + 0.74 * air - 1.01 * night


def nsf_hours(obs, last):
    """24 hourly surface temps (C) for a day from hourly rows (dew, sfc, air, hour); gaps filled.
    Returns (temps, n_estimated) or (None, 0) if fewer than 12 hours have a reading or an estimate."""
    vals, est = [None] * 24, 0
    for dew, sfc, air, h in obs:
        if not 0 <= h < 24:
            continue
        if sfc is not None and -60 < sfc < 40:
            vals[h] = sfc
        elif vals[h] is None and air is not None and dew is not None and -60 < air < 40 and -60 < dew < 40:
            vals[h] = ("e", nsf_est_sfc(air, dew, h))
    have = [i for i, v in enumerate(vals) if v is not None]
    if len(have) < 12:
        return None, 0
    out = []
    for i, v in enumerate(vals):
        if isinstance(v, tuple):
            est += 1
            out.append(v[1])
        else:
            out.append(v)
    # fill gaps: linear between known hours; before the first, from the previous day's last hour; after the last, hold
    known = [(i, v) for i, v in enumerate(out) if v is not None]
    for i in range(24):
        if out[i] is None:
            prev = next(((j, v) for j, v in reversed(known) if j < i), None)
            nxt = next(((j, v) for j, v in known if j > i), None)
            if prev and nxt:
                out[i] = prev[1] + (nxt[1] - prev[1]) * (i - prev[0]) / (nxt[0] - prev[0])
            elif nxt:
                out[i] = nxt[1] if last is None else last + (nxt[1] - last) * (i + 1) / (nxt[0] + 1)
            else:
                out[i] = prev[1]
    return [min(0.0, t) for t in out], est


def nsf_day(st, day, depth_cm, swe_mm, temps, est=0):
    """Advance the model state by one day. st: dict (or None to start). temps: 24 hourly surface temps or None (no data:
    geometry is updated, temperatures held). Returns (state, metrics or None)."""
    H = (depth_cm or 0) / 100.0
    if H < 0.05:
        return {"date": day.isoformat(), "H": H, "layers": [], "T": [], "ts": None, "acc": 0, "since": None,
                "buried": (st or {}).get("buried", [])}, None
    st = dict(st or {})
    layers = [list(l) for l in st.get("layers") or []]
    T = list(st.get("T") or [])
    oldH = st.get("H") or 0.0
    ts_last = st.get("ts")
    buried = list(st.get("buried") or [])
    acc, since = st.get("acc", 0), st.get("since")
    new_cm = (H - oldH) * 100 if layers else 0.0
    # burial of the old surface
    if layers and new_cm >= NSF_BURY_CM:
        if acc >= NSF_MIN_HOURS:
            buried.append({"buried": day.isoformat(), "formed_from": since, "facet_hours": int(acc),
                           "new_snow_cm": round(new_cm, 1)})
        acc, since = 0, None
    # layers
    if not layers:
        rho0 = swe_mm / H if swe_mm else 250.0
        layers = [[H, max(80.0, min(450.0, rho0))]]
    else:
        tot = sum(l[0] for l in layers)
        dH = H - tot
        if dH > 0.005:
            mass = sum(l[0] * l[1] for l in layers)
            dswe = max(0.0, swe_mm - mass) if swe_mm else dH * 100
            layers.insert(0, [dH, max(50.0, min(300.0, dswe / dH))])
        elif dH < -0.005:
            f = H / tot
            layers = [[l[0] * f, l[1] / f] for l in layers]
    if swe_mm:
        mass = sum(l[0] * l[1] for l in layers)
        if mass > 0:
            g = swe_mm / mass
            layers = [[l[0], max(50.0, min(550.0, l[1] * g))] for l in layers]
    # merge thin layers so the list stays short (keeps the top 3 as they are)
    while len(layers) > 40:
        i = min(range(3, len(layers) - 1), key=lambda j: layers[j][0] + layers[j + 1][0])
        a, b = layers[i], layers[i + 1]
        th = a[0] + b[0]
        layers[i:i + 2] = [[th, (a[0] * a[1] + b[0] * b[1]) / th]]
    # grid
    n = max(5, int(round(H / 0.01)))
    hz = H / n
    z = [(i + 0.5) * hz for i in range(n)]
    edges, e = [], 0.0
    for l in layers:
        e += l[0]
        edges.append(e)
    rho = []
    for zz in z:
        j = next((k for k, ed in enumerate(edges) if zz < ed), len(layers) - 1)
        rho.append(layers[j][1])
    k = [nsf_k(r) for r in rho]
    ts0 = ts_last if ts_last is not None else (temps[0] if temps else -5.0)
    if not T:
        T = [ts0 * (1 - zz / H) for zz in z]
    else:
        m = len(T)
        oz = [(i + 0.5) * oldH / m for i in range(m)]

        def interp(x):
            if x <= oz[0]:
                return T[0]
            if x >= oz[-1]:
                return T[-1]
            i = min(int(x / (oldH / m) - 0.5), m - 2)
            w = (x - oz[i]) / (oz[i + 1] - oz[i])
            return T[i] + (T[i + 1] - T[i]) * w
        if H > oldH + 0.005:
            top = H - oldH
            T = [ts0 if zz < top else interp(zz - top) for zz in z]
        else:
            T = [interp(zz * oldH / H) for zz in z]
    if temps is None:
        st.update(date=day.isoformat(), H=H, layers=[[round(a, 4), round(b, 1)] for a, b in layers],
                  T=[round(t, 2) for t in T], acc=acc, since=since, buried=buried)
        return st, None
    sub, dt_ = 6, 600.0
    cap = [r * NSF_C_ICE * hz / dt_ for r in rho]
    kint = [2 * k[i] * k[i + 1] / (k[i] + k[i + 1]) / hz for i in range(n - 1)]
    a_top, a_bot = 2 * k[0] / hz, 2 * k[-1] / hz
    Bc = [cap[i] + (kint[i] if i < n - 1 else 0) + (kint[i - 1] if i > 0 else 0) for i in range(n)]
    Bc[0] += a_top
    Bc[-1] += a_bot
    prev = ts0
    hours10, r10max, g10max = 0, None, None
    for h in range(24):
        for s in range(sub):
            Ts = prev + (temps[h] - prev) * (s + 1) / sub
            D = [cap[i] * T[i] for i in range(n)]
            D[0] += a_top * Ts
            cp, dp = [0.0] * n, [0.0] * n
            cp[0] = -kint[0] / Bc[0] if n > 1 else 0.0
            dp[0] = D[0] / Bc[0]
            for i in range(1, n):
                A = -kint[i - 1]
                mm = Bc[i] - A * cp[i - 1]
                cp[i] = (-kint[i] / mm) if i < n - 1 else 0.0
                dp[i] = (D[i] - A * dp[i - 1]) / mm
            T[-1] = dp[-1]
            for i in range(n - 2, -1, -1):
                T[i] = dp[i] - cp[i] * T[i + 1]
            T = [min(0.0, t) for t in T]
        prev = temps[h]
        Ts = temps[h]
        if H >= 0.12:
            x = 0.10
            i = min(int(x / hz - 0.5), n - 2)
            T10 = T[i] + (T[i + 1] - T[i]) * (x - z[i]) / hz
            g = (T10 - Ts)  # C per 10 cm (positive: warmer below)
            r = g / nsf_crit((T10 + Ts) / 2)
            g10max = g if g10max is None else max(g10max, g)
            r10max = r if r10max is None else max(r10max, r)
            if r > 1:
                hours10 += 1
    if hours10 and since is None:
        since = day.isoformat()
    acc += hours10
    st.update(date=day.isoformat(), H=H, layers=[[round(a, 4), round(b, 1)] for a, b in layers],
              T=[round(t, 2) for t in T], ts=round(temps[-1], 2), acc=acc, since=since, buried=buried)
    met = None
    if g10max is not None:
        met = {"nsf_h10": hours10, "nsf_r10": round(r10max, 2), "nsf_g10": round(g10max, 1), "nsf_acc": int(acc),
               "nsf_est": est}
    return st, met


def update_nsf(data, rows, today):
    """Run the near-surface model forward from its saved state (or from the season start) through the latest row."""
    st = data.get("nsf")
    if st and st.get("v") != NSF_VERSION:
        print("Near-surface model inputs or code changed: rerunning it from the season start")
        st = None
        for r in rows:
            for c in ("nsf_h10", "nsf_r10", "nsf_g10", "nsf_acc", "nsf_est"):
                r[c] = None
    last = dt.date.fromisoformat(st["date"]) if st else dt.date(1900, 1, 1)
    changed = False
    for r in rows:
        d = dt.date.fromisoformat(r["date"])
        if d <= last:
            continue
        if r.get("lb_depth_cm") is None:
            break
        temps, est = None, 0
        try:
            temps, est = nsf_hours(surface_hours(d), (st or {}).get("ts"))
        except Exception as e:
            print(f"{d}: hourly surface data not reachable for the near-surface model ({e})")
        if temps is None and (today - d).days <= 6:
            print(f"{d}: not enough hourly readings yet; near-surface model will catch up next run")
            break
        st, met = nsf_day(st, d, r["lb_depth_cm"], r.get("lb_swe_mm"), temps, est)
        for c in ("nsf_h10", "nsf_r10", "nsf_g10", "nsf_acc", "nsf_est"):
            r[c] = met[c] if met else None
        changed = True
    if st:
        st["v"] = NSF_VERSION
        data["nsf"] = st
    return changed


# ---------- CAIC reported avalanches ----------
ASPECT = {"N": "North", "NE": "Northeast", "E": "East", "SE": "Southeast", "S": "South", "SW": "Southwest",
          "W": "West", "NW": "Northwest"}
TYPE = {"HS": "Hard slab", "SS": "Soft slab", "WS": "Wet slab", "L": "Dry loose", "WL": "Wet loose", "C": "Cornice fall",
        "I": "Ice fall", "SF": "Slush flow", "G": "Glide", "R": "Roof", "U": "Unknown"}
TRIGGER = {"N": "Natural", "NC": "Natural (cornice)", "NE": "Natural (earthquake)", "NI": "Natural (ice fall)",
           "NL": "Natural (loose)", "NS": "Natural (slab)", "NR": "Natural (rock fall)", "NO": "Natural (other)",
           "AS": "Skier", "AR": "Snowboarder", "AI": "Snowshoer / hiker", "AM": "Snowmobile", "AB": "Explosive (air blast)",
           "AE": "Explosive", "AA": "Artillery", "AL": "Avalauncher", "AC": "Cornice fall (human)", "AX": "Explosive",
           "AH": "Helicopter explosive", "AK": "Snowcat", "AV": "Vehicle", "AF": "Foot", "AW": "Wildlife", "AU": "Human (unknown)",
           "AO": "Human (other)", "AY": "Ski patrol", "AD": "Gas exploder", "AP": "Pickaxe", "U": "Unknown"}
BAND = {">TL": 2, "TL": 1, "<TL": 0}


def _len(v, unit):
    """Length as text the page reads: feet as 12' or inches as 6\"."""
    if v in (None, ""):
        return ""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    u = (unit or "").lower()
    if u in ("in", "inches", "inch"):
        return f'{round(v)}"'
    if u in ("cm",):
        return f'{round(v / 2.54)}"'
    if u in ("m", "meters", "metres"):
        return f"{round(v * 3.28084):,}'"
    return f"{round(v):,}'"  # feet


def caic_avalanches(since=None, until=None):
    q = {"r[latitude_gteq]": BOX["lat0"], "r[latitude_lteq]": BOX["lat1"], "r[longitude_gteq]": BOX["lon0"],
         "r[longitude_lteq]": BOX["lon1"], "per": 1000}
    if since:
        q["r[observed_at_gteq]"] = since
    if until:
        q["r[observed_at_lt]"] = until
    out, page = [], 1
    while True:
        q["page"] = page
        lst = json.loads(fetch(f"{CAIC_API}/avalanche_observations?" + urllib.parse.urlencode(q)))
        out += lst
        if len(lst) < 1000:
            break
        page += 1
    return out


def av_record(a):
    t = dt.datetime.fromisoformat(a["observed_at"].replace("Z", "+00:00")).astimezone(DEN)
    elev = html.unescape(a.get("elevation") or "").strip()
    zone = (a.get("backcountry_zone") or {}).get("title") or ""
    name = next((x for x in (a.get("path"), a.get("landmark"), a.get("location"), a.get("area")) if x and str(x).strip()), "")
    asp = ASPECT.get((a.get("aspect") or "").upper())
    title = str(name).strip() or (f"{asp}-facing slope" if asp else "Avalanche") + (f", {zone}" if zone else "")
    size = " ".join(x for x in (a.get("relative_size"), a.get("destructive_size")) if x)
    rep = (a.get("observation_report") or {}).get("external_canonical_report")
    ef = a.get("elevation_feet") or (a.get("start_zone_elevation") if (a.get("start_zone_elevation_units") or "ft") == "ft" else None)
    return dict(id=a["id"], url=rep or "", date=t.date().isoformat(), title=title[:120], area=zone,
                aspect=asp or "", band=BAND.get(elev), band_label=elev, elevation=_len(ef, "ft") if ef else "",
                type=TYPE.get((a.get("type_code") or "").upper(), ""), problem=(a.get("problem_type") or "").replace("Unknown", ""),
                trigger=TRIGGER.get((a.get("primary_trigger") or "").upper(), a.get("primary_trigger") or ""),
                size=size, depth=_len(a.get("crown_average"), a.get("crown_units")),
                width=_len(a.get("width_average"), a.get("width_units")),
                vertical=_len(a.get("vertical_average"), a.get("vertical_units")),
                number=a.get("number"), incident=bool(a.get("is_incident")),
                lat=a.get("latitude"), lng=a.get("longitude"))


def update_avalanches(data, today):
    try:
        lst = caic_avalanches(since="2026-08-01")
    except Exception as e:
        print(f"::warning::CAIC avalanche list not reachable ({e})")
        return False
    now = dt.datetime.now(DEN).date()
    recs = [av_record(a) for a in lst]
    recs = [r for r in recs if r["date"] <= now.isoformat()]  # a few CAIC records carry future (mistyped) dates
    recs.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    old = data.get("avalanches") or []
    if recs == old:
        return False
    data["avalanches"] = recs
    print(f"Avalanches this season in the Loveland box: {len(recs)} (was {len(old)})")
    return True


def ensure_history(today):
    """Write past seasons (to 2026-07-31) once; rewrite each October so the season just ended moves into history."""
    cutoff = dt.date(today.year if today.month >= 8 else today.year - 1, 8, 1)
    if os.path.exists(HIST):
        h = json.load(open(HIST, encoding="utf-8"))
        if h.get("until") == cutoff.isoformat():
            return False
    lst = caic_avalanches(until=cutoff.isoformat())
    recs = [av_record(a) for a in lst]
    recs = [r for r in recs if "2008-08-01" <= r["date"] < cutoff.isoformat()]
    recs.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    with open(HIST, "w", encoding="utf-8") as f:
        json.dump({"until": cutoff.isoformat(), "box": BOX, "avalanches": recs}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Wrote {HIST}: {len(recs)} past avalanches")
    return True


# ---------- CAIC danger ratings ----------
RATING = {"low": "L", "moderate": "M", "considerable": "C", "high": "H", "extreme": "X", "norating": "G"}


def _in_ring(x, y, ring):
    c = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


def _danger_fetch(query):
    """Day-1 danger record for the zone holding Loveland Pass from one CAIC forecast query, or None."""
    areas = json.loads(fetch(f"{CAIC_SITE}/avid/products/all/area?productType=avalancheforecast&{query}"))
    prods = json.loads(fetch(f"{CAIC_SITE}/avid/products/all?productType=avalancheforecast&{query}"))
    x, y = LOVELAND_PASS
    area_id = None
    for f in areas.get("features", []):
        g = f["geometry"]
        polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
        if any(_in_ring(x, y, p[0]) for p in polys):
            area_id = f.get("id") or (f.get("properties") or {}).get("id")
            break
    fc = next((p for p in prods if p.get("type") == "avalancheforecast" and p.get("areaId") == area_id), None)
    if not fc:
        return None
    days = (fc.get("dangerRatings") or {}).get("days") or []
    probs = (fc.get("avalancheProblems") or {}).get("days") or []
    if not days:
        return None
    d = days[0]  # day 1 is the forecast for that day; day 2 is an outlook
    t = dt.datetime.fromisoformat(d["date"].replace("Z", "+00:00")).astimezone(DEN).date()
    r = {k: RATING.get(str(d.get(k, "")).lower()) for k in ("alp", "tln", "btl")}
    if not any(r.values()):
        return None  # noForecast
    return dict(date=t.isoformat(), above=r["alp"] or "G", near=r["tln"] or "G", below=r["btl"] or "G",
                problems=[p.get("type") for p in (probs[0] if probs else [])], issued=fc.get("issueDateTime"))


def update_danger(data, today):
    """The current forecast, plus past days: CAIC's feed answers for a past moment with ?datetime=, so each day is filled
    from the forecast that was in force at 2:30 pm that day (CAIC issues the next day's around 4:30 pm)."""
    stored = {d["date"]: d for d in data.get("danger", [])}
    changed = False

    def put(rec):
        nonlocal changed
        if rec and stored.get(rec["date"]) != rec:
            stored[rec["date"]] = rec
            changed = True
            print(f"{rec['date']}: CAIC danger above/near/below treeline {rec['above']}/{rec['near']}/{rec['below']}")

    try:
        put(_danger_fetch("includeExpired=true"))
    except Exception as e:
        print(f"::warning::CAIC forecast not reachable ({e})")
    d = dt.date.fromisoformat(data.get("danger_checked") or SEASON_START)
    checked = None
    while d < today:
        if d.isoformat() not in stored:
            t = dt.datetime.combine(d, dt.time(14, 30), DEN).astimezone(dt.timezone.utc)
            try:
                rec = _danger_fetch("datetime=" + t.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
            except Exception as e:
                print(f"{d}: past CAIC forecast not reachable ({e}); will retry next run")
                break
            if rec and rec["date"] == d.isoformat():
                put(rec)
        checked = d
        d += dt.timedelta(days=1)
    if checked and checked.isoformat() != data.get("danger_checked"):
        data["danger_checked"] = checked.isoformat()
        changed = True
    if changed:
        data["danger"] = sorted(stored.values(), key=lambda d: d["date"])
    return changed


# ---------- main ----------
COLS = ["date", "lb_depth_cm", "lb_swe_mm", "lb_prcp_mm", "lb_tavg_c", "lb_tmax_c", "lb_tmin_c", "lb_density_pct",
        "abt_wind_kmh", "abt_gust_kmh", "abt_wdir_deg", "abt_hours", "abt_src", "sfc_min_c", "td_min_c",
        "gp_depth_cm", "gp_swe_mm", "gp_prcp_mm", "gp_tavg_c", "gp_tmax_c", "gp_tmin_c", "gp_density_pct"]
GP_COLS = [c for c in COLS if c.startswith("gp_")]


def main():
    data = json.load(open(DATA, encoding="utf-8")) if os.path.exists(DATA) else {}
    data.setdefault("rows", [])
    rows = data["rows"]
    by_date = {r["date"]: r for r in rows}
    today = dt.datetime.now(DEN).date()
    yesterday = today - dt.timedelta(days=1)
    start = (dt.date.fromisoformat(rows[-1]["date"]) - dt.timedelta(days=3)) if rows else dt.date.fromisoformat(SEASON_START)
    days = [start + dt.timedelta(days=i) for i in range((yesterday - start).days + 1)]
    if days:
        load_hourly(WIND_STN, days[0], days[-1])
        load_hourly(SFC_STN, max(days[0], SFC_START), days[-1])
    try:
        sn = snotel(days[0].isoformat(), yesterday.isoformat()) if days else {}
    except Exception as e:
        print(f"::warning::NRCS SNOTEL data not reachable ({e}); days will be added on the next run")
        sn = {}
    changed = []
    for d in days:
        k = d.isoformat()
        g = sn.get(k)
        if k not in by_date:
            if not g or g["lb_depth_cm"] is None or g["lb_tavg_c"] is None:
                print(f"{k}: Loveland Basin daily values not published yet - skipped.")
                break
            row = {c: None for c in COLS}
            row["date"] = k
            rows.append(row)
            by_date[k] = row
        row = by_date[k]
        before = dict(row)
        if g:
            for c, v in g.items():
                if v is not None:
                    row[c] = float(v)
        if row.get("abt_wind_kmh") is None and (today - d).days <= FILL_DAYS:
            w = wind_day(d)
            if w:
                row.update(w)
        if row.get("sfc_min_c") is None and (today - d).days <= FILL_DAYS:
            s = surface_day(d)
            if s:
                row.update(s)
        if row != before:
            changed.append(k)
    rows.sort(key=lambda r: r["date"])
    # Grizzly Peak SNOTEL: a second snow site; fetched from the first row missing it (the whole season on the first run)
    gp_missing = [r["date"] for r in rows if r.get("gp_depth_cm") is None
                  and (today - dt.date.fromisoformat(r["date"])).days <= FILL_DAYS]
    gp_from = min([gp_missing[0]] + ([days[0].isoformat()] if days else [])) if gp_missing else (days[0].isoformat() if days else None)
    if gp_from:
        try:
            gp = snotel(gp_from, yesterday.isoformat(), GP_TRIPLET, "gp")
        except Exception as e:
            print(f"::warning::Grizzly Peak SNOTEL data not reachable ({e})")
            gp = {}
        for r in rows:
            g = gp.get(r["date"])
            if not g:
                continue
            new = {c: (None if g.get(c) is None else float(g[c])) for c in GP_COLS}
            new = {c: v for c, v in new.items() if v is not None}
            if any(r.get(c) != v for c, v in new.items()):
                r.update(new)
                if r["date"] not in changed:
                    changed.append(r["date"])
        changed.sort()
    # fill station gaps in older rows too (the CAIC API keeps the record), up to FILL_DAYS back
    gaps = [r for r in rows if (today - dt.date.fromisoformat(r["date"])).days <= FILL_DAYS
            and (r.get("abt_wind_kmh") is None or r.get("td_min_c") is None
                 or (r.get("sfc_min_c") is None and r["date"] >= SFC_START.isoformat()))]
    if gaps:
        g0, g1 = dt.date.fromisoformat(gaps[0]["date"]), dt.date.fromisoformat(gaps[-1]["date"])
        load_hourly(WIND_STN, g0, g1)
        load_hourly(SFC_STN, max(g0, SFC_START), g1)
        for r in gaps:
            d = dt.date.fromisoformat(r["date"])
            before = dict(r)
            if r.get("abt_wind_kmh") is None:
                w = wind_day(d)
                if w:
                    r.update(w)
            if r.get("sfc_min_c") is None or r.get("td_min_c") is None:
                s = surface_day(d)
                if s:
                    r.update({k: v for k, v in s.items() if r.get(k) is None})
            if r != before and r["date"] not in changed:
                changed.append(r["date"])
        changed.sort()
    # the near-surface faceting model was taken off the page (Dec 28, 2026); clear its old output from the data file
    nsf_changed = data.pop("nsf", None) is not None
    for r in rows:
        for c in [c for c in r if c.startswith("nsf_")]:
            del r[c]
    av_changed = update_avalanches(data, today)
    try:
        h_changed = ensure_history(today)
    except Exception as e:
        print(f"::warning::avalanche history not written ({e})")
        h_changed = False
    dg_changed = update_danger(data, today)
    if not (changed or av_changed or dg_changed or nsf_changed):
        print("No new data." + (" (history file written)" if h_changed else ""))
        return
    data["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    for k in changed[-7:]:
        r = by_date[k]
        print(f"{k}: Loveland Basin depth {r['lb_depth_cm']} cm, SWE {r['lb_swe_mm']} mm, precip {r['lb_prcp_mm']} mm, "
              f"{r['lb_tavg_c']} °C | A-Basin summit wind {r.get('abt_wind_kmh')} km/h, gust {r.get('abt_gust_kmh')} | "
              f"surface min {r.get('sfc_min_c')} °C | Grizzly Peak depth {r.get('gp_depth_cm')} cm, "
              f"precip {r.get('gp_prcp_mm')} mm")
    if len(changed) > 7:
        print(f"... and {len(changed) - 7} earlier days")


if __name__ == "__main__":
    main()
