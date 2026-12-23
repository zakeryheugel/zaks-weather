# zaks-weather

A local weather dashboard in **one Docker container running one process**. It
fetches from [api.weather.gov](https://www.weather.gov/documentation/services-web-api),
caches the result to disk with atomic writes, and serves a static page that keeps
working when the internet does not.

```
container (python:3.13-slim, 1 process)
  └── server.py — Flask
        ├── GET /            static HTML page (vanilla JS, no CDN, no build step)
        ├── GET /api/weather cached weather as JSON
        ├── GET /api/health  liveness + staleness
        ├── POST /api/refresh force a refetch
        └── background thread refetches when the cache TTL expires
```

No nginx, no bash scripts, no cron, no sidecar. Everything above happens inside
the single container process.

---

## Quick start

```bash
docker compose up -d --build
```

Then open <http://localhost:8080>.

The first start may show a brief "waiting for the first successful fetch" banner
while it pulls the initial snapshot. After that, the cache is on disk.

Run it without compose:

```bash
docker build -t zaks-weather .
docker run -d --name zaks-weather -p 8080:8080 \
  -e LAT=33.7490 -e LON=-84.3880 \
  -v weather-cache:/data \
  --restart unless-stopped \
  zaks-weather
```

---

## Outage-resilience behaviour

This is the point of the project, so here is exactly what happens in each case.

### The cache never hard-expires

`CACHE_TTL_SECONDS` (default 600) only decides **when the server tries to
refetch**. It never decides when it stops serving. If api.weather.gov is
unreachable, the dashboard keeps showing the last good snapshot with a visible
stale-data banner:

> **Showing cached data — 6h 12m ago**
> Refresh is failing (`Connection refused`). Data below is from 21:04 Tue, Dec 23.

The page renders normally; only the banner changes. You can still read the
forecast you had before the outage.

### Writes are atomic, so a crash can't corrupt the cache

Every successful fetch follows this order:

1. Serialize the payload to a temp file **in the same directory** as the main
   cache file — `<CACHE_FILE>.tmp` — so the promotion is a same-filesystem
   rename.
2. `flush()` + `os.fsync()` it, so the bytes are on disk before anyone looks.
3. **Re-read the temp file and parse it.** Confirm it is complete, valid JSON and
   that it has a `fetchedAt` timestamp and at least one non-empty data section.
4. Only then `os.replace(tmp, CACHE_FILE)` — an atomic rename. Readers see either
   the old file or the new one, never a half-written file.

If validation fails at step 3, the temp file is deleted and the existing cache is
left untouched. A truncated download or a malformed response can never clobber
good data.

At steady state there is **exactly one JSON cache file** on disk. Temp files are
transient — renamed into place, never accumulated. Each fetch overwrites any temp
file a previous attempt left behind.

### Startup recovery

On container start the server:

* sweeps and deletes any leftover `.tmp` files in the cache directory (from a
  kill or a power loss mid-write);
* loads the main cache file if it is there and valid;
* starts with **no cache and fetches fresh** if the file is missing or corrupt.

A corrupt cache never crashes the container. The worst case is a cold start.

### Cold start with no network

The page still loads. Every section shows the reason the fetch failed and the
timestamp of the last attempt, and the background loop keeps retrying — it
recovers on its own the moment the network returns.

### Surviving container rebuilds

`CACHE_FILE` points into `/data`, which `docker-compose.yml` mounts as a named
volume. Rebuilding or recreating the container does not discard the cache, so
you keep your last known weather across a deploy.

---

## Configuration

All settings are environment variables.

| Variable | Default | Meaning |
| --- | --- | --- |
| `LAT` | `33.7490` | Latitude for the points lookup (Atlanta, GA) |
| `LON` | `-84.3880` | Longitude for the points lookup |
| `CACHE_FILE` | `/data/weather-cache.json` | Cache path. Point this at a bind-mounted volume to survive rebuilds. |
| `CACHE_TTL_SECONDS` | `600` | How old the cache may get before a refetch is attempted. Never hard-expires. |
| `REFRESH_INTERVAL_SECONDS` | `60` | How often the background loop checks whether a refetch is due. |
| `FETCH_TIMEOUT_SECONDS` | `20` | Per-request timeout to api.weather.gov. |
| `LOCATION_LABEL` | *(empty)* | Label shown in the page title. |
| `USER_AGENT` | `zaks-weather-dashboard/1.0 (...)` | weather.gov requires a descriptive User-Agent; override it here if you like. |
| `API_BASE` | `https://api.weather.gov` | Override to point at a mirror or a fixture. |
| `REFRESH_ON_START` | `1` | Set to `0` to skip the initial fetch. |
| `PORT` | `8080` | Listen port. |
| `LOG_LEVEL` | `INFO` | Standard Python log level. |

`CACHE_FILE` must be writable by the container's non-root `weather` user (uid
10001). If you bind-mount a host directory instead of the named volume, make sure
that directory is writable by uid 10001.

---

## Endpoints

| Route | Method | Purpose |
| --- | --- | --- |
| `/` | GET | The dashboard page. |
| `/api/weather` | GET | The full cached payload plus cache metadata (`available`, `fetchedAt`, `ageSeconds`, `stale`, `error`). |
| `/api/health` | GET | `{"status": "ok"\|"cold", "stale": bool, "ageSeconds": number}` — used by the Docker `HEALTHCHECK`. |
| `/api/refresh` | GET/POST | Force an immediate refetch. Synchronous, so the UI can await a real result. |

---

## What it fetches

One points lookup resolves the coordinates to a NWS grid, then four sections are
fetched independently — a failure in one does not block the others:

| Section | Endpoint | Notes |
| --- | --- | --- |
| `current` | `/gridpoints/{gridId}/{x},{y}/stations` → `/stations/{id}/observations/latest` | Tries the nearest stations in order, then falls back to the gridpoint itself. |
| `hourly` | `properties.forecastHourly` | ~156 hourly periods. |
| `daily` | `properties.forecast` | 14 periods (the "7-day" detail). |
| `alerts` | `/alerts/active?zone={forecastZone}` | Falls back to a point lookup if the zone query fails. |

The page reads the API's own GeoJSON shapes directly — no remapping layer.
Observation values are converted to °F / mph / inHg for display because the
observations endpoint reports in metric units.

---

## Running without Docker

For development, any Python 3.11+ works:

```bash
pip install flask
LAT=33.7490 LON=-84.3880 CACHE_FILE=/tmp/w.json PORT=8080 python server.py
```

---

## Publishing

`.github/workflows/build-and-publish.yml` builds the image and pushes it to
`ghcr.io/<owner>/<repo>` on pushes to `main`/`master` and on `v*` tags. Pull
requests build but do not publish. It uses the built-in `GITHUB_TOKEN`; the
package needs no extra secret, though the first push may require you to set the
package's visibility under the repo's Packages settings.

---

## Third-party components

* **weather-icons** (erikflowers/weather-icons), MIT license — bundled locally in
  `static/assets/weather-icons/` so the dashboard has zero external network
  dependencies.
* Weather data from [api.weather.gov](https://www.weather.gov/documentation/services-web-api),
  provided by the U.S. National Weather Service. This product uses
  weather.gov data but is not endorsed by or affiliated with the NWS or NOAA.
