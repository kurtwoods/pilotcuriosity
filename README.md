# Pilot Curiosity

A dashboard that shows the nearest airplane to you, plus the weather at airports you choose. It's a tiny always-on display that shows the aircraft currently closest to you: callsign, tail number, type, altitude, speed, heading, and distance/direction. Swipe left to see the latest METAR for nearby airports.

It's a single Python script (standard library only) plus one HTML page, designed to run on something like a Raspberry Pi and show on any old tablet or spare screen. The page uses plain ES5 and old-WebView-safe CSS, so it works on very old browsers (it was built for a Kindle Fire).

```
ADS-B source ──► server.py (polls, picks nearest) ──► http://<host>:8080/ ──► index.html on your display
aviationweather.gov ─► METARs ─┘
```

## Quick start

Requires Python 3.8+ (3.9+ for timezone support). No packages to install.

```sh
# Try it with fake data first: no network, no config needed
python3 server.py --mock

# Real data
cp config.example.json config.json
$EDITOR config.json        # set lat, lon (required), plus anything else you like
python3 server.py
```

Then open `http://<host>:8080/` on the display (`http://localhost:8080/` on the same machine). Tap the page once to go fullscreen.

## Run as a service (Linux)

To start Pilot Curiosity at boot and restart it if it crashes, install it as a systemd service. Put the project where it will live permanently, create your `config.json`, then:

```sh
sudo ./install-service.sh
```

It runs as the user who called `sudo` (override with `--user NAME`) from the project's directory. After editing `config.json`, apply changes with `sudo systemctl restart pilotcuriosity`.

```sh
systemctl status pilotcuriosity     # is it running?
journalctl -u pilotcuriosity -f     # live logs
sudo ./install-service.sh --uninstall
./install-service.sh --dry-run      # print the unit file without installing anything
```

If you set `port` below 1024, add `AmbientCapabilities=CAP_NET_BIND_SERVICE` to the unit file (or just keep the default 8080).

## Configuration

Settings live in `config.json` (ignored by git, since it holds your location). Any key you leave out falls back to the default below. Set `NEAREST_CONFIG=/path/to/file.json` to use a different file.

| Key | Default | Meaning |
|---|---|---|
| `source` | `"adsblol"` | Where aircraft come from: `adsblol`, `airplaneslive`, `adsbfi`, `stratux`, or `mock` (offline demo data) |
| `lat`, `lon` | none | Your position in decimal degrees. Required for the online sources |
| `radius_nm` | `25` | Search radius in nautical miles (max 250) |
| `poll_seconds` | `90` | How often to query the aircraft source |
| `active_start`, `active_end` | `"07:30"`, `"18:00"` | Local-time window (24h) in which to poll. Outside it the screen goes black. A window that crosses midnight works |
| `timezone` | host local time | IANA name such as `"America/Chicago"` |
| `include_ground` | `false` | Include aircraft on the ground |
| `rank_by` | `"slant"` | `"slant"` ranks by 3D distance (including altitude); `"horizontal"` by ground distance only |
| `ground_elevation_ft` | `0` | Your elevation (MSL), used for slant range |
| `known_tails` | `[]` | Tail numbers you recognise. The display turns cyan when one is the nearest aircraft |
| `metar_stations` | `[]` | Airport codes for METAR pages. ICAO (`KIND`) or 3-character US FAA codes (`IND`, `2R2`) |
| `metar_poll_seconds` | `300` | How often to refresh METARs |
| `metar_return_seconds` | `60` | After swiping to a METAR page, return to the aircraft after this many seconds (`0` = stay) |
| `port` | `8080` | HTTP port |
| `airplaneslive_api_key` | none | Needed only for `source: "airplaneslive"` |
| `stratux_url` | `"http://192.168.10.1"` | Stratux address (default for a Stratux's own Wi-Fi) |
| `stratux_use_gps` | `true` | Use the Stratux's GPS fix as your position |

## Data sources

| Source | Notes |
|---|---|
| [adsb.lol](https://adsb.lol) | Default. Free, no key |
| [adsb.fi](https://adsb.fi) | Free, no key |
| [airplanes.live](https://airplanes.live) | Requires an API key |
| [Stratux](https://github.com/stratux/stratux) | Local ADS-B receiver. **Untested**: written from the Stratux docs, not verified against real hardware |
| `mock` | Cycles through sample aircraft and METARs. Used by `--mock` |

METARs come from [aviationweather.gov](https://aviationweather.gov) (NOAA), free and keyless.

These are community-run services, so please be considerate: the default 90-second poll is plenty, and each source has its own terms of use. The displayed data is for casual interest and must not be used for navigation or flight planning.

## How it works

- `server.py` polls the source on `poll_seconds` and keeps only the nearest aircraft in memory. It serves `/` (the page), `/api/nearest` and `/api/metar` (JSON).
- `index.html` re-reads those endpoints every 10 seconds and draws the result. If the data goes stale it shows `NO DATA` rather than a wrong aircraft.
- Altitude is ADS-B barometric altitude, so it is shown as MSL, and as a flight level at or above 18,000 ft.

## Security

The server has **no authentication** and listens on all network interfaces (`0.0.0.0`). Run it on a trusted home network and do not expose the port to the internet. No endpoint returns your coordinates, but they are sent to the aircraft data source with each request.

## Files

| File | Purpose |
|---|---|
| `server.py` | Poller and HTTP server |
| `index.html` | The display page |
| `config.example.json` | Template for your `config.json` |
| `install-service.sh` | Installs/removes the systemd service (Linux) |
