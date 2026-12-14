#!/usr/bin/env python3
"""Pilot Curiosity: nearest-aircraft display server.

Polls an ADS-B source (adsb.lol now, a Stratux later) every `poll_seconds`
during the active window, keeps the nearest aircraft in memory, and serves it
to a tiny web page at http://<host>:<port>/.  Optionally also fetches the latest
METAR for each airport in `metar_stations` (swipe left on the page to see them).
Python 3.8+, standard library only.

Usage:
    python3 server.py          # uses config.json (copy config.example.json to start)
    python3 server.py --mock   # offline demo data, no network or config needed

The NEAREST_CONFIG environment variable can point at a different config file.
There is no authentication: run it on a trusted network only (see README.md).
"""
import datetime
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9: falls back to the host's local time
    ZoneInfo = None

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "pilotcuriosity/1.0"

DEFAULTS = {
    "source": "adsblol",            # "adsblol", "airplaneslive", "adsbfi", "stratux", or "mock" (offline demo data)
    "lat": None,                    # your position (required for the online sources)
    "lon": None,
    "radius_nm": 25,                # search radius for the online sources (max 250)
    "poll_seconds": 90,
    "active_start": "07:30",        # local time, 24h
    "active_end": "18:00",
    "timezone": None,               # e.g. "America/Chicago"; None = host local time
    "include_ground": False,        # show aircraft taxiing/parked?
    "rank_by": "slant",             # "slant" = 3D distance incl. altitude, "horizontal" = ground distance only
    "ground_elevation_ft": 0,       # your elevation MSL; subtracted from aircraft altitude for slant range
    "known_tails": [],              # tail numbers you know, e.g. ["N172SP", "N911LF"]; display turns cyan when one is nearest
    "metar_stations": [],           # ICAO (or US FAA, e.g. "IND") codes to show as METAR pages (swipe left)
    "metar_poll_seconds": 300,      # METARs are issued hourly (plus specials), so 5 min is plenty
    "metar_return_seconds": 60,     # swiped to a METAR page? go back to the aircraft after this long (0 = stay)
    "port": 8080,
    "airplaneslive_api_key": None,  # required by airplanes.live; sent as X-API-Key
    "stratux_url": "http://192.168.10.1",   # Stratux default address
    "stratux_use_gps": True,        # use the Stratux's own GPS fix as "you"
}

state = {"active": False, "aircraft": None, "updated": None, "error": None}
metar_state = {"metars": [], "updated": None, "error": None}
lock = threading.Lock()


# ---------------------------------------------------------------- helpers
def load_config():
    """DEFAULTS overlaid with the user's config file (any key may be omitted)."""
    path = os.environ.get("NEAREST_CONFIG", os.path.join(HERE, "config.json"))
    cfg = dict(DEFAULTS)
    try:
        with open(path) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        # Not fatal: --mock works without one, and the checks in main() catch a missing lat/lon.
        print("No config file at %s (copy config.example.json to config.json); using defaults" % path,
              file=sys.stderr)
    return cfg


def parse_hm(s):
    h, m = s.split(":")
    return datetime.time(int(h), int(m))


def now_local(cfg):
    if cfg["timezone"] and ZoneInfo:
        return datetime.datetime.now(ZoneInfo(cfg["timezone"]))
    return datetime.datetime.now()


def is_active(cfg):
    t = now_local(cfg).time()
    s, e = parse_hm(cfg["active_start"]), parse_hm(cfg["active_end"])
    return s <= t < e if s <= e else (t >= s or t < e)


def haversine_nm(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 3440.065 * 2 * math.asin(math.sqrt(a))


def bearing_deg(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def get_json(url, timeout=10, headers=None):
    req = urllib.request.Request(url, headers=dict({"User-Agent": UA}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- sources
# Each source returns a list of normalized dicts:
#   callsign, reg, type, desc, alt (ft int | "ground" | None),
#   speed (kt | None), dist (nm), bearing (deg from you), track (deg)

def fetch_readsb(cfg, url, headers=None):
    """Shared parser for readsb-style APIs (adsb.lol, airplanes.live, adsb.fi).
    The aircraft list is under "ac" (adsb.lol, airplanes.live) or "aircraft" (adsb.fi)."""
    data = get_json(url, headers=headers)
    out = []
    for ac in data.get("ac") or data.get("aircraft") or []:
        if "lat" not in ac or "lon" not in ac:
            continue
        alt = ac.get("alt_baro")
        out.append({
            "callsign": (ac.get("flight") or "").strip(),
            "reg": ac.get("r") or "",
            "type": ac.get("t") or "",
            "desc": ac.get("desc") or "",
            "alt": alt if alt == "ground" or isinstance(alt, (int, float)) else None,
            "speed": ac.get("gs"),
            "dist": haversine_nm(cfg["lat"], cfg["lon"], ac["lat"], ac["lon"]),
            "bearing": bearing_deg(cfg["lat"], cfg["lon"], ac["lat"], ac["lon"]),
            "track": ac.get("track"),
        })
    return out


def fetch_adsblol(cfg):
    return fetch_readsb(cfg, "https://api.adsb.lol/v2/point/%s/%s/%s" %
                        (cfg["lat"], cfg["lon"], cfg["radius_nm"]))


def fetch_airplaneslive(cfg):
    # airplanes.live now rejects keyless requests with 403 "Missing or invalid API key"
    key = cfg.get("airplaneslive_api_key")
    if not key:
        raise RuntimeError("airplanes.live needs an API key: set airplaneslive_api_key in config.json")
    return fetch_readsb(cfg, "https://api.airplanes.live/v2/point/%s/%s/%s" %
                        (cfg["lat"], cfg["lon"], cfg["radius_nm"]), headers={"X-API-Key": key})


def fetch_adsbfi(cfg):
    return fetch_readsb(cfg, "https://opendata.adsb.fi/api/v2/lat/%s/lon/%s/dist/%s" %
                        (cfg["lat"], cfg["lon"], cfg["radius_nm"]))


def fetch_stratux(cfg):
    """Stratux: /getSituation = own GPS, /getTraffic = dict of aircraft.
    NOTE: written from the Stratux docs, not yet tested against real hardware.
    Stratux does not report aircraft type, only an emitter category."""
    base = cfg["stratux_url"].rstrip("/")
    lat, lon = cfg["lat"], cfg["lon"]
    if cfg["stratux_use_gps"]:
        sit = get_json(base + "/getSituation")
        if sit.get("GPSFixQuality", 0) > 0:
            lat, lon = sit["GPSLatitude"], sit["GPSLongitude"]
    if lat is None or lon is None:
        raise RuntimeError("no GPS fix and no lat/lon in config")
    out = []
    for ac in get_json(base + "/getTraffic").values():
        if not ac.get("Position_valid") or ac.get("Age", 0) > 20:
            continue
        on_ground = ac.get("OnGround")
        out.append({
            "callsign": (ac.get("Tail") or "").strip(),
            "reg": (ac.get("Reg") or "").strip(),
            "type": "",
            "desc": "",
            "alt": "ground" if on_ground else ac.get("Alt"),
            "speed": ac.get("Speed") if ac.get("Speed_valid") else None,
            "dist": haversine_nm(lat, lon, ac["Lat"], ac["Lng"]),
            "bearing": bearing_deg(lat, lon, ac["Lat"], ac["Lng"]),
            "track": ac.get("Track"),
        })
    return out


MOCK_AIRCRAFT = [
    # airline: callsign + tail shown
    {"callsign": "UAL1234", "reg": "N37281", "type": "B738", "desc": "BOEING 737-800",
     "alt": 4200, "speed": 215, "dist": 3.2, "bearing": 45, "track": 270},
    # no callsign: tail number becomes the headline
    {"callsign": "", "reg": "N172SP", "type": "C172", "desc": "CESSNA 172S SKYHAWK SP",
     "alt": 2500, "speed": 98, "dist": 1.4, "bearing": 200, "track": 90},
    # long callsign, high altitude
    {"callsign": "SWA2847", "reg": "N8650F", "type": "B737", "desc": "BOEING 737-700",
     "alt": 36000, "speed": 462, "dist": 12.8, "bearing": 315, "track": 120},
    # missing speed/altitude, short ident
    {"callsign": "LIFE5", "reg": "N911LF", "type": "EC35", "desc": "EUROCOPTER EC-135",
     "alt": None, "speed": None, "dist": 0.6, "bearing": 90, "track": 0},
]
_mock_i = [0]


def fetch_mock(cfg):
    """Offline demo data: no network, no API calls. Returns one aircraft per poll,
    cycling through MOCK_AIRCRAFT so every display variant gets exercised."""
    ac = dict(MOCK_AIRCRAFT[_mock_i[0] % len(MOCK_AIRCRAFT)])
    _mock_i[0] += 1
    return [ac]


SOURCES = {"adsblol": fetch_adsblol, "airplaneslive": fetch_airplaneslive, "adsbfi": fetch_adsbfi,
           "stratux": fetch_stratux, "mock": fetch_mock}


FT_PER_NM = 6076.12


def rank_distance(a, cfg):
    """Distance used to pick the nearest aircraft. Slant range = sqrt(horizontal^2 + vertical^2).
    Aircraft on the ground or with no altitude get zero vertical offset (horizontal only).
    The displayed "dist" stays horizontal either way."""
    if cfg["rank_by"] != "slant" or not isinstance(a["alt"], (int, float)):
        return a["dist"]
    vert_nm = (a["alt"] - cfg["ground_elevation_ft"]) / FT_PER_NM
    return math.hypot(a["dist"], vert_nm)


def norm_tail(s):
    """Case/punctuation-insensitive form of a tail number: 'n-172sp' -> 'N172SP'."""
    return "".join(c for c in (s or "").upper() if c.isalnum())


def nearest(aircraft, cfg):
    if not cfg["include_ground"]:
        aircraft = [a for a in aircraft if a["alt"] != "ground"]
    best = min(aircraft, key=lambda a: rank_distance(a, cfg)) if aircraft else None
    if best:
        known = set(norm_tail(t) for t in cfg["known_tails"])
        best["known"] = bool(best["reg"]) and norm_tail(best["reg"]) in known
    return best


# ---------------------------------------------------------------- poller
def poll_loop(cfg):
    fetch = SOURCES[cfg["source"]]
    while True:
        active = cfg["source"] == "mock" or is_active(cfg)  # mock ignores the schedule
        with lock:
            state["active"] = active
        if active:
            try:
                best = nearest(fetch(cfg), cfg)
                with lock:
                    state.update(aircraft=best, updated=time.time(), error=None)
            except Exception as e:  # keep last good data; page shows it going stale
                with lock:
                    state["error"] = str(e)
                print("fetch failed:", e, file=sys.stderr)
        else:
            with lock:
                state["aircraft"] = None
        time.sleep(cfg["poll_seconds"])


# ---------------------------------------------------------------- METAR
# Source: aviationweather.gov (NOAA), free and keyless.  One request covers every station.
METAR_URL = "https://aviationweather.gov/api/data/metar?format=json&hours=3&ids="

MOCK_METARS = {
    "KIND": {"icaoId": "KIND", "name": "Indianapolis Intl, IN, US", "fltCat": "VFR", "temp": 13, "dewp": -1,
             "wdir": 180, "wspd": 16, "wgst": 25, "visib": "10+", "altim": 1015.2,
             "clouds": [{"cover": "FEW", "base": 10000}, {"cover": "FEW", "base": 25000}]},
    "KHUF": {"icaoId": "KHUF", "name": "Terre Haute/Hulman Fld, IN, US", "fltCat": "MVFR", "temp": 6, "dewp": 4,
             "wdir": "VRB", "wspd": 4, "wgst": None, "visib": 4, "altim": 1008.0,
             "clouds": [{"cover": "BKN", "base": 2500}]},
    "KLAF": {"icaoId": "KLAF", "name": "Lafayette/Purdue Univ, IN, US", "fltCat": "IFR", "temp": 2, "dewp": 2,
             "wdir": 340, "wspd": 9, "wgst": None, "visib": 1.5, "altim": 1001.4,
             "clouds": [{"cover": "OVC", "base": 600}]},
    "KXYZ": {"icaoId": "KXYZ", "name": "Mock Fog Field", "fltCat": "LIFR", "temp": 0, "dewp": 0,
             "wdir": 0, "wspd": 0, "wgst": None, "visib": 0.25, "altim": 1022.0,
             "clouds": [{"cover": "VV", "base": 100}]},
}


def fmt_vis(v):
    """Visibility in statute miles as pilots write it: '10+', '3', '1 1/2', '1/4'."""
    if v is None or isinstance(v, str):
        return v
    q = v * 4
    if abs(q - round(q)) > 0.01:  # 1/8, 1/16 ...: just show the decimal
        return "%g" % v
    whole, frac = divmod(int(round(q)), 4)
    f = ["", "1/4", "1/2", "3/4"][frac]
    return " ".join(x for x in (str(whole) if whole else "", f) if x) or "0"


def sky_summary(m):
    """The lowest ceiling (BKN/OVC/VV) if there is one, else the lowest cloud layer, else clear."""
    layers = [c for c in (m.get("clouds") or []) if c.get("base") is not None]
    layers.sort(key=lambda c: c["base"])
    ceil = [c for c in layers if c["cover"] in ("BKN", "OVC", "VV")]
    pick = (ceil or layers or [None])[0]
    if pick:
        return "%s%03d" % (pick["cover"], round(pick["base"] / 100)), bool(ceil)
    return (m.get("cover") or "CLR"), False


def normalize_metar(m):
    raw = m.get("rawOb") or ""
    a = re.search(r"\bA(\d{4})\b", raw)  # "A2997" is exact; the API's hPa value needs converting
    if a:
        altim = int(a.group(1)) / 100.0
    elif m.get("altim") is not None:
        altim = round(m["altim"] * 0.02953, 2)
    else:
        altim = None
    sky, ceiling = sky_summary(m)
    obs = m.get("obsTime") or time.time()
    return {
        "icao": m.get("icaoId"), "name": m.get("name") or "", "cat": m.get("fltCat") or "",
        "obs": obs, "obs_z": datetime.datetime.fromtimestamp(obs, datetime.timezone.utc).strftime("%H%MZ"),
        "temp": m.get("temp"), "dewp": m.get("dewp"),
        "wdir": m.get("wdir"), "wspd": m.get("wspd"), "wgst": m.get("wgst"),
        "vis": fmt_vis(m.get("visib")), "altim": altim, "sky": sky, "ceiling": ceiling,
    }


def fetch_metars(cfg):
    """Latest METAR per configured station, in config order. A station with no recent report
    comes back as {"icao": ..., "missing": True}."""
    stations = cfg["metar_stations"]
    if cfg["source"] == "mock":
        found = {}
        for i, s in enumerate(stations):
            m = MOCK_METARS.get(s) or dict(MOCK_METARS["KIND"], icaoId=s, name="Mock Airport %d" % (i + 1))
            m = dict(m, obsTime=time.time() - 60 * (7 + 11 * i))
            found[s] = normalize_metar(m)
    else:
        found = {}
        for m in get_json(METAR_URL + ",".join(stations)):
            n = normalize_metar(m)
            if n["icao"] not in found or n["obs"] > found[n["icao"]]["obs"]:
                found[n["icao"]] = n
    return [found.get(s, {"icao": s, "missing": True}) for s in stations]


def metar_loop(cfg):
    while True:
        try:
            metars = fetch_metars(cfg)
            with lock:
                metar_state.update(metars=metars, updated=time.time(), error=None)
        except Exception as e:  # keep last good data; page shows it going stale
            with lock:
                metar_state["error"] = str(e)
            print("metar fetch failed:", e, file=sys.stderr)
        time.sleep(cfg["metar_poll_seconds"])


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    cfg = None

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/nearest":
            with lock:
                snap = dict(state)
            snap["age"] = None if snap["updated"] is None else round(time.time() - snap["updated"])
            snap["poll_seconds"] = self.cfg["poll_seconds"]
            self._send(200, json.dumps(snap).encode(), "application/json")
        elif path == "/api/metar":
            with lock:
                snap = dict(metar_state)
                active = state["active"]
            now = time.time()
            snap["metars"] = [dict(m, obs_age=None if m.get("missing") else round(now - m["obs"]))
                              for m in snap["metars"]]
            snap["active"] = active or self.cfg["source"] == "mock"
            snap["age"] = None if snap["updated"] is None else round(now - snap["updated"])
            snap["poll_seconds"] = self.cfg["metar_poll_seconds"]
            snap["return_seconds"] = self.cfg["metar_return_seconds"]
            self._send(200, json.dumps(snap).encode(), "application/json")
        elif path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, *args):  # keep the console quiet
        pass


def main():
    cfg = load_config()
    if "--mock" in sys.argv[1:]:  # demo data, no network: python3 server.py --mock
        cfg["source"] = "mock"
        cfg["poll_seconds"] = min(cfg["poll_seconds"], 10)  # cycle demo aircraft quickly
    if cfg["rank_by"] not in ("slant", "horizontal"):
        sys.exit('rank_by must be "slant" or "horizontal"')
    if not isinstance(cfg["known_tails"], list):
        sys.exit('known_tails must be a list, e.g. ["N172SP", "N911LF"]')
    if cfg["source"] not in SOURCES:
        sys.exit("source must be one of: " + ", ".join(SOURCES))
    if cfg["source"] in ("adsblol", "airplaneslive", "adsbfi") and (cfg["lat"] is None or cfg["lon"] is None):
        sys.exit("Set lat and lon in config.json")
    st = cfg["metar_stations"]
    if not isinstance(st, list) or not all(isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9]{3,4}", x) for x in st):
        sys.exit('metar_stations must be a list of ICAO codes, e.g. ["KIND", "KHUF"]')
    # US FAA identifiers are 3 characters (IND, or with digits, e.g. 2R2); the weather feed
    # wants the ICAO form (KIND, K2R2)
    cfg["metar_stations"] = [("K" + x if len(x) == 3 else x).upper() for x in st]
    Handler.cfg = cfg
    threading.Thread(target=poll_loop, args=(cfg,), daemon=True).start()
    if cfg["metar_stations"]:
        threading.Thread(target=metar_loop, args=(cfg,), daemon=True).start()
    print("Serving on http://0.0.0.0:%d  (source=%s, active %s-%s, metar=%s)" %
          (cfg["port"], cfg["source"], cfg["active_start"], cfg["active_end"],
           ",".join(cfg["metar_stations"]) or "off"))
    ThreadingHTTPServer(("0.0.0.0", cfg["port"]), Handler).serve_forever()


if __name__ == "__main__":
    main()
