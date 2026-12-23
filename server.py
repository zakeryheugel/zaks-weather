"""Single-process weather dashboard: Flask UI + api.weather.gov client + atomic disk cache.

One container runs one process. Everything the dashboard needs - the static page,
the cached JSON, and the upstream fetches - lives here, so an internet or power
outage only costs freshness, never availability.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, send_from_directory

LOG = logging.getLogger("zaks-weather")

# ---------------------------------------------------------------- config

USER_AGENT = os.environ.get(
    "USER_AGENT",
    "zaks-weather-dashboard/1.0 "
    "(https://github.com/zakeryheugel/zaks-weather; local dashboard)",
)
API_BASE = os.environ.get("API_BASE", "https://api.weather.gov")
LAT = float(os.environ.get("LAT", "33.7490"))  # Atlanta, GA
LON = float(os.environ.get("LON", "-84.3880"))
CACHE_FILE = Path(os.environ.get("CACHE_FILE", "/data/weather-cache.json"))
CACHE_TTL = int(float(os.environ.get("CACHE_TTL_SECONDS", "600")))
FETCH_TIMEOUT = int(float(os.environ.get("FETCH_TIMEOUT_SECONDS", "20")))
REFRESH_INTERVAL = int(float(os.environ.get("REFRESH_INTERVAL_SECONDS", "60")))
REFRESH_ON_START = os.environ.get("REFRESH_ON_START", "1") not in {"0", "false", "no"}
LOCATION_LABEL = os.environ.get("LOCATION_LABEL", "").strip()

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = Flask(__name__, static_folder=None)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- http client


def http_get_json(url: str) -> dict:
    """GET a weather.gov URL and return parsed JSON, or raise on any problem."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/geo+json, application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        if resp.status != 200:
            raise RuntimeError(f"{url} returned HTTP {resp.status}")
        raw = resp.read()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{url} did not return a JSON object")
    return data


class WeatherCache:
    """Holds the dashboard payload and persists it with atomic writes.

    Invariants:
      * at most one JSON file ever exists at CACHE_FILE - temp files are written
        beside it with a ".tmp" suffix and moved into place with os.replace(),
        which is atomic within a directory on the same filesystem;
      * a temp file is promoted only after it re-reads as valid JSON and passes
        the shape check, so a truncated download can never clobber good data;
      * the cache never hard-expires: TTL decides when we *try* to refresh, not
        when we stop serving.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # Serialises store() so two concurrent writers cannot each delete the
        # other's temp file mid-write. Held only for the duration of a write.
        self._write_lock = threading.Lock()
        self._data = None
        self._fetched_at = None  # UTC ISO of the last good store
        self._error = None  # last upstream failure, surfaced in the UI
        self._last_attempt = None
        self._inflight = False

    @property
    def path(self):
        return CACHE_FILE

    @property
    def tmp_path(self):
        # Same directory as the main file: os.replace() needs one filesystem.
        return CACHE_FILE.with_name(CACHE_FILE.name + ".tmp")

    def load(self) -> None:
        """Load the persisted cache; never raises. Sweeps leftover temp files."""
        self._sweep_tmp()
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except FileNotFoundError:
            LOG.info("no cache file at %s - starting cold", self.path)
            return
        except (OSError, ValueError) as exc:
            LOG.warning(
                "cache file %s unreadable/corrupt (%s) - starting cold", self.path, exc
            )
            return
        if not self._validate(payload):
            LOG.warning("cache file %s failed validation - starting cold", self.path)
            return
        self._data = payload
        self._fetched_at = payload.get("fetchedAt")
        LOG.info("loaded cache from %s (fetchedAt=%s)", self.path, self._fetched_at)

    def _sweep_tmp(self) -> None:
        """Delete transient .tmp files left behind by a kill or power loss."""
        directory = self.path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            LOG.warning("cannot create cache directory %s: %s", directory, exc)
            return
        try:
            leftovers = sorted(directory.glob("*.tmp"))
        except OSError:
            return
        for stale in leftovers:
            try:
                stale.unlink()
                LOG.info("removed leftover temp file %s", stale)
            except OSError as exc:
                LOG.warning("could not remove %s: %s", stale, exc)

    @staticmethod
    def _validate(payload) -> bool:
        """Accept only payloads that look like a real weather snapshot."""
        if not isinstance(payload, dict):
            return False
        if not isinstance(payload.get("fetchedAt"), str):
            return False
        sections = payload.get("sections")
        if not isinstance(sections, dict) or not sections:
            return False
        return any(isinstance(v, dict) and v.get("data") for v in sections.values())

    def age_seconds(self):
        if not self._fetched_at:
            return None
        try:
            stamp = datetime.fromisoformat(self._fetched_at)
        except ValueError:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())

    def is_stale(self) -> bool:
        age = self.age_seconds()
        return age is None or age > CACHE_TTL

    def snapshot(self) -> dict:
        """The document handed to the browser. Always well-formed, never raises."""
        with self._lock:
            age = self.age_seconds()
            data = self._data or {}
            return {
                "location": {"label": LOCATION_LABEL, "lat": LAT, "lon": LON},
                "cache": {
                    "available": self._data is not None,
                    "fetchedAt": self._fetched_at,
                    "ageSeconds": age,
                    "ttlSeconds": CACHE_TTL,
                    "stale": self.is_stale(),
                    "error": self._error,
                    "lastAttempt": self._last_attempt,
                    "refreshing": self._inflight,
                },
                "grid": data.get("grid"),
                "forecastOffice": data.get("forecastOffice"),
                "errors": data.get("errors", {}),
                "sections": data.get("sections", {}),
            }

    def store(self, payload: dict) -> None:
        """Validate, write to a temp file, then atomically promote it.

        Callers are serialised by _write_lock: the temp file has a fixed name,
        so overlapping writes would otherwise unlink each other's in-flight file.
        """
        if not self._validate(payload):
            raise ValueError("refusing to cache an invalid payload")

        with self._write_lock:
            self._store_locked(payload)

    def _store_locked(self, payload: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        tmp = self.tmp_path
        # A previous attempt may have left one behind; overwrite it outright so
        # temp files never accumulate.
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

        blob = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())

        # Re-read what we just wrote: proof it is complete and parseable before
        # it is allowed to replace the live cache.
        with open(tmp, "r", encoding="utf-8") as fh:
            check = json.load(fh)
        if not self._validate(check):
            tmp.unlink(missing_ok=True)
            raise ValueError("temp cache failed validation; keeping previous cache")

        os.replace(tmp, self.path)  # atomic on the same filesystem

        with self._lock:
            self._data = payload
            self._fetched_at = payload.get("fetchedAt")
            self._error = None

    def note_failure(self, message: str) -> None:
        with self._lock:
            self._error = message
            self._last_attempt = _now_iso()
        LOG.warning("refresh failed: %s - serving cached data", message)

    def mark_attempt(self) -> None:
        with self._lock:
            self._last_attempt = _now_iso()


CACHE = WeatherCache()
_stop = threading.Event()


# ---------------------------------------------------------------- upstream


def station_candidates(point_props: dict):
    """Nearest observation stations for this gridpoint, closest first."""
    url = (
        f"{API_BASE}/gridpoints/{point_props['gridId']}/"
        f"{point_props['gridX']},{point_props['gridY']}/stations"
    )
    try:
        stations = http_get_json(url).get("features", [])
    except Exception as exc:  # noqa: BLE001 - one section must not block the rest
        LOG.warning("station list unavailable: %s", exc)
        return []
    ids = [
        f.get("properties", {}).get("stationIdentifier")
        for f in stations
        if f.get("properties", {}).get("stationIdentifier")
    ]
    # The API already returns them by distance; keep that order, drop dupes.
    seen = set()
    return [i for i in ids if not (i in seen or seen.add(i))][:5]


def first_ok(attempts):
    """Try each (label, fetcher) in order; return (data, error_message)."""
    last_error = "no data source available"
    for label, fetch in attempts:
        try:
            return fetch(), None
        except Exception as exc:  # noqa: BLE001 - report and fall through
            last_error = f"{label}: {exc}"
            LOG.debug("source attempt failed (%s): %s", label, exc)
    return None, last_error


def fetch_current(point_props: dict) -> dict:
    """Latest observation, falling back through nearby stations then gridpoint.

    Many ASOS stations report an empty textDescription and no icon, so those two
    fields are backfilled from the gridpoint's own current-conditions block.
    """
    attempts = []
    for station_id in station_candidates(point_props):
        attempts.append(
            (
                station_id,
                (
                    lambda sid: lambda: http_get_json(
                        f"{API_BASE}/stations/{sid}/observations/latest"
                    )
                )(station_id),
            )
        )
    attempts.append(("gridpoint", lambda: point_props))
    data, error = first_ok(attempts)
    if data is None:
        raise RuntimeError(error or "current conditions unavailable")

    props = data.get("properties")
    if isinstance(props, dict):
        if not props.get("textDescription"):
            props["textDescription"] = point_props.get("textDescription") or ""
        if not props.get("icon"):
            props["icon"] = point_props.get("icon")
    return {"data": data, "error": error}


def fetch_gridpoint(url_key: str, point_props: dict) -> dict:
    url = point_props.get(url_key)
    if not url:
        raise RuntimeError(f"points metadata has no {url_key}")
    return {"data": http_get_json(url), "error": None}


def fetch_alerts(point_props: dict) -> dict:
    zone = point_props.get("forecastZone")
    if zone:
        zone_id = urllib.parse.quote(zone.rsplit("/", 1)[-1])
        try:
            return {
                "data": http_get_json(f"{API_BASE}/alerts/active?zone={zone_id}"),
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001 - alerts are a bonus section
            LOG.warning("zone alerts failed (%s); trying point lookup", exc)
    return {
        "data": http_get_json(f"{API_BASE}/alerts/active?point={LAT},{LON}"),
        "error": None,
    }


def build_payload() -> dict:
    """Fetch every section fresh. Raises only if nothing at all could be read."""
    point = http_get_json(f"{API_BASE}/points/{LAT:.4f},{LON:.4f}")
    props = point.get("properties") or {}
    if not props:
        raise RuntimeError("points lookup returned no properties")

    sections = {}
    errors = {}

    def grab(name, fn):
        try:
            sections[name] = fn()
        except Exception as exc:  # noqa: BLE001 - partial success is still useful
            errors[name] = str(exc)
            LOG.warning("section %s failed: %s", name, exc)

    grab("current", lambda: fetch_current(props))
    grab("hourly", lambda: fetch_gridpoint("forecastHourly", props))
    grab("daily", lambda: fetch_gridpoint("forecast", props))
    grab("alerts", lambda: fetch_alerts(props))

    if not sections:
        raise RuntimeError(
            "all upstream sections failed: " + "; ".join(errors.values())
        )

    return {
        "version": 1,
        "fetchedAt": _now_iso(),
        "location": {"lat": LAT, "lon": LON},
        "grid": {
            "id": props.get("gridId"),
            "x": props.get("gridX"),
            "y": props.get("gridY"),
        },
        "forecastOffice": props.get("forecastOffice"),
        "sections": sections,
        "errors": errors,
    }


def refresh() -> bool:
    """One fetch-and-store cycle. Returns True if the cache was updated."""
    with CACHE._lock:
        if CACHE._inflight:
            return False
        CACHE._inflight = True
    CACHE.mark_attempt()
    try:
        payload = build_payload()
        CACHE.store(payload)
        LOG.info("cache updated (%d sections)", len(payload["sections"]))
        return True
    except Exception as exc:  # noqa: BLE001
        CACHE.note_failure(str(exc))
        return False
    finally:
        with CACHE._lock:
            CACHE._inflight = False


# ---------------------------------------------------------------- scheduler


def scheduler_loop() -> None:
    """TTL-driven refresher. Failures are logged and retried on the next tick."""
    while not _stop.is_set():
        try:
            if CACHE.is_stale():
                refresh()
        except Exception as exc:  # noqa: BLE001 - the loop must survive anything
            LOG.exception("scheduler error: %s", exc)
        _stop.wait(max(REFRESH_INTERVAL, 5))


def start_scheduler() -> None:
    threading.Thread(target=scheduler_loop, name="cache-refresh", daemon=True).start()


# ---------------------------------------------------------------- routes


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/weather")
def api_weather():
    return jsonify(CACHE.snapshot())


@app.route("/api/refresh", methods=["GET", "POST"])
def api_refresh():
    """Manual refresh. Synchronous so the UI can await a real result."""
    ok = refresh()
    return jsonify({"ok": ok, "cache": CACHE.snapshot()["cache"]})


@app.get("/api/health")
def api_health():
    snap = CACHE.snapshot()["cache"]
    return jsonify(
        {
            "status": "ok" if snap["available"] else "cold",
            "stale": snap["stale"],
            "ageSeconds": snap["ageSeconds"],
        }
    )


@app.get("/assets/<path:name>")
def asset_files(name):
    """Bundled static assets (icon fonts) referenced by the page."""
    return send_from_directory(STATIC_DIR / "assets", name)


@app.get("/static/<path:name>")
def static_files(name):
    return send_from_directory(STATIC_DIR, name)


# ---------------------------------------------------------------- entrypoint


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    LOG.info(
        "starting: lat=%s lon=%s cache=%s ttl=%ss", LAT, LON, CACHE_FILE, CACHE_TTL
    )
    CACHE.load()

    if REFRESH_ON_START and CACHE.is_stale():
        # Best effort: a cold start with no network still serves the page.
        threading.Thread(target=refresh, name="initial-fetch", daemon=True).start()

    start_scheduler()

    def shutdown(signum, _frame):
        LOG.info("received signal %s - shutting down", signum)
        _stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
