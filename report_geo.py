"""Local, approximate IP lookup for report analytics. No IP leaves the service."""

import gzip
import json
import os
import shutil
import tempfile
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from urllib.request import urlopen

import maxminddb


_lock = Lock()
_last_attempt = -3601.0
_database = Path(os.environ.get("REPORT_GEO_DB", "/tmp/cartago-dbip-city.mmdb"))
_bundled = Path(__file__).resolve().parent / "geo"


def _download():
    today = date.today()
    months = (today, today.replace(day=1) - timedelta(days=1))
    for month in months:
        url = f"https://download.db-ip.com/free/dbip-city-lite-{month:%Y-%m}.mmdb.gz"
        temporary = None
        try:
            with urlopen(url, timeout=15) as source, gzip.GzipFile(fileobj=source) as unpacked:
                with tempfile.NamedTemporaryFile(dir=_database.parent, delete=False) as target:
                    temporary = Path(target.name)
                    shutil.copyfileobj(unpacked, target)
            with maxminddb.open_database(str(temporary)) as reader:
                reader.metadata()
            temporary.replace(_database)
            return
        except (OSError, ValueError, maxminddb.InvalidDatabaseError):
            if temporary:
                temporary.unlink(missing_ok=True)


def warm_location_database():
    global _last_attempt
    production = bool(os.environ.get("RAILWAY_ENVIRONMENT_ID"))
    if _database.exists() or (not production and os.environ.get("REPORT_GEO_DOWNLOAD") != "1"):
        return
    with _lock:
        now = monotonic()
        if now - _last_attempt < 3600:
            return
        _last_attempt = now
    Thread(target=_download, daemon=True).start()


@lru_cache(maxsize=1)
def _reader():
    return maxminddb.open_database(str(_database))


@lru_cache(maxsize=1)
def _countries():
    with gzip.open(_bundled / "dbip-country-lite.mmdb.gz", "rb") as data:
        return maxminddb.open_database(data, mode=maxminddb.MODE_FD)


@lru_cache(maxsize=2)
def _regional_ranges(version):
    with gzip.open(_bundled / f"dbip-ciudades-ipv{version}.bin.gz", "rb") as data:
        return data.read()


@lru_cache(maxsize=1)
def _regional_names():
    with gzip.open(_bundled / "dbip-nombres.json.gz", "rt", encoding="utf-8") as data:
        return json.load(data)


def _regional_place(ip):
    address = ip.packed
    width = len(address)
    size = 2 * width + 4
    rows = _regional_ranges(ip.version)
    left, right = 0, len(rows) // size
    while left < right:
        mid = (left + right) // 2
        offset = mid * size
        if rows[offset:offset + width] <= address:
            left = mid + 1
        else:
            right = mid
    if not left:
        return ""
    offset = (left - 1) * size
    if address > rows[offset + width:offset + 2 * width]:
        return ""
    name = int.from_bytes(rows[offset + 2 * width:offset + size], "big")
    return _regional_names()[name]


def _format_place(record):
    divisions = record.get("subdivisions") or [{}]
    locations = [record.get("city", {}), divisions[0], record.get("country", {})]
    names = [(loc.get("names") or {}).get("es") or (loc.get("names") or {}).get("en") for loc in locations]
    return ", ".join(dict.fromkeys(name for name in names if name))[:200]


def approximate_location(ip):
    if not ip or not ip.is_global:
        return ""
    if _database.exists():
        try:
            name = _format_place(_reader().get(str(ip)) or {})
            if name:
                return name
        except (OSError, ValueError, maxminddb.InvalidDatabaseError):
            pass
    try:
        return _regional_place(ip) or _format_place(_countries().get(str(ip)) or {})
    except (OSError, ValueError, maxminddb.InvalidDatabaseError):
        return ""
