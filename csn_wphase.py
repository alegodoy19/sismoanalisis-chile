"""Lookup of published CSN W-phase (Mww) solutions.

This module does NOT attempt to derive Mww from a Brune spectrum. It only
attaches an Mww when the CSN's public W-phase moment-tensor catalogue contains
an event with a sufficiently close origin time and hypocentral position.
Unmatched events remain pending. The W-phase inversion itself requires a
moment-tensor Green-function database and is not implemented in this web app.
"""
from __future__ import annotations

import math
import re
import threading
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

import requests

CSN_WPHASE_URL = "https://www.csn.uchile.cl/focalmechanism/"
CSN_WPHASE_BASE = "https://www.csn.uchile.cl"
USER_AGENT = "SismoAnalisisChile/0.9 (CSN W-phase catalogue attribution)"
CATALOG_TTL_SECONDS = 180
DETAIL_TTL_SECONDS = 180
MAX_MATCH_TIME_SECONDS = 120.0
MAX_MATCH_DISTANCE_KM = 100.0

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
_LOCK = threading.RLock()
_CATALOG_CACHE: dict[str, Any] = {"expires": 0.0, "rows": [], "fetchedAt": None}
_DETAIL_CACHE: dict[str, dict[str, Any]] = {}


class _TableParser(HTMLParser):
    """Extract table rows, text cells and links without a new HTML dependency."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict[str, Any]] = []
        self._row: list[dict[str, Any]] | None = None
        self._cell: dict[str, Any] | None = None
        self._in_cell = False

    def handle_starttag(self, tag: str, attrs):
        attrs = dict(attrs)
        if tag.lower() == "tr":
            self._row = []
        elif tag.lower() in {"td", "th"} and self._row is not None:
            self._cell = {"text": "", "links": []}
            self._in_cell = True
        elif tag.lower() == "a" and self._cell is not None:
            href = attrs.get("href")
            if href:
                self._cell["links"].append(href)

    def handle_data(self, data: str):
        if self._in_cell and self._cell is not None:
            self._cell["text"] += data

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if tag in {"td", "th"} and self._cell is not None and self._row is not None:
            self._cell["text"] = " ".join(self._cell["text"].split())
            self._row.append(self._cell)
            self._cell = None
            self._in_cell = False
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append({
                    "cells": [cell["text"] for cell in self._row],
                    "links": [link for cell in self._row for link in cell["links"]],
                })
            self._row = None
            self._cell = None
            self._in_cell = False


def _parse_datetime(value: str) -> datetime | None:
    match = re.search(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})", str(value))
    if not match:
        return None
    try:
        return datetime.strptime(f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_float(value: str) -> float | None:
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(value).replace(",", "."))
    if not match:
        return None
    try:
        number = float(match.group(0))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    value = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(value)))


def parse_catalog_html(html: str, base_url: str = CSN_WPHASE_BASE) -> list[dict[str, Any]]:
    parser = _TableParser()
    parser.feed(html or "")
    events = []
    for row in parser.rows:
        cells = row["cells"]
        if len(cells) < 5:
            continue
        origin = _parse_datetime(cells[0])
        lat, lon, magnitude, depth = (_parse_float(cells[i]) for i in range(1, 5))
        detail_path = next((url for url in row["links"] if "/focalmechanism/detail/" in url), None)
        if origin is None or None in (lat, lon, magnitude, depth) or not detail_path:
            continue
        events.append({
            "originTime": origin.isoformat().replace("+00:00", "Z"),
            "latitude": lat,
            "longitude": lon,
            "catalogMagnitude": magnitude,
            "depthKm": depth,
            "detailUrl": urljoin(base_url, detail_path),
        })
    # The CSN page can repeat the same event; keep one row per origin/detail URL.
    unique = {}
    for event in events:
        unique[(event["originTime"], event["detailUrl"])] = event
    return list(unique.values())


def parse_detail_html(html: str) -> dict[str, Any] | None:
    """Read the most recent W-phase centroid solution row from a CSN detail page."""
    parser = _TableParser()
    parser.feed(html or "")
    solutions = []
    for row in parser.rows:
        cells = row["cells"]
        if len(cells) < 11:
            continue
        created = _parse_datetime(cells[0])
        if created is None:
            continue
        # CSN detail table: creation UTC, 6 nodal-plane values, centroid lat/lon/depth, Mw, beachball.
        lat, lon, depth, mw = (_parse_float(cells[i]) for i in (7, 8, 9, 10))
        if None in (lat, lon, depth, mw) or not (3.0 <= mw <= 9.8):
            continue
        solutions.append({
            "solutionCreatedUTC": created.isoformat().replace("+00:00", "Z"),
            "centroidLatitude": lat,
            "centroidLongitude": lon,
            "centroidDepthKm": depth,
            "value": mw,
        })
    if not solutions:
        return None
    return max(solutions, key=lambda row: row["solutionCreatedUTC"])


def _get_catalog(force: bool = False) -> tuple[list[dict[str, Any]], str | None, str | None]:
    now = time.time()
    with _LOCK:
        if not force and _CATALOG_CACHE["expires"] > now:
            return list(_CATALOG_CACHE["rows"]), _CATALOG_CACHE.get("fetchedAt"), None
    try:
        response = _SESSION.get(CSN_WPHASE_URL, timeout=(4, 12))
        response.raise_for_status()
        rows = parse_catalog_html(response.text)
        if not rows:
            return [], None, "El catálogo W-phase del CSN respondió, pero no se reconocieron filas de eventos."
        fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with _LOCK:
            _CATALOG_CACHE.update({
                "rows": rows,
                "expires": now + CATALOG_TTL_SECONDS,
                "fetchedAt": fetched_at,
            })
        return rows, fetched_at, None
    except Exception as exc:
        return [], None, f"No fue posible consultar el catálogo W-phase del CSN: {str(exc)[:180]}"


def _get_detail(url: str) -> tuple[dict[str, Any] | None, str | None]:
    now = time.time()
    with _LOCK:
        cached = _DETAIL_CACHE.get(url)
        if cached and cached["expires"] > now:
            return cached.get("detail"), cached.get("error")
    try:
        response = _SESSION.get(url, timeout=(4, 12))
        response.raise_for_status()
        detail = parse_detail_html(response.text)
        error = None if detail else "La ficha W-phase no contiene una fila de solución interpretable."
        with _LOCK:
            _DETAIL_CACHE[url] = {"detail": detail, "error": error, "expires": now + DETAIL_TTL_SECONDS}
        return detail, error
    except Exception as exc:
        return None, f"No fue posible consultar la ficha W-phase del CSN: {str(exc)[:180]}"


def lookup_csn_mww(origin_time: str, latitude: float, longitude: float,
                   max_time_seconds: float = MAX_MATCH_TIME_SECONDS,
                   max_distance_km: float = MAX_MATCH_DISTANCE_KM) -> dict[str, Any]:
    """Match a preliminary event to the CSN-published W-phase catalogue.

    The magnitude is returned as Mww only when both temporal and spatial
    match tolerances are satisfied and the corresponding detail page contains
    a published moment-tensor solution. Otherwise no Mww value is fabricated.
    """
    base = {
        "value": None,
        "type": "Mww",
        "method": "Inversión de tensor de momento de fase W",
        "source": "Centro Sismológico Nacional",
        "sourceUrl": CSN_WPHASE_URL,
        "status": "not_found",
        "message": "El evento todavía no aparece en el catálogo público W-phase del CSN.",
        "matchTimeToleranceSeconds": float(max_time_seconds),
        "matchDistanceToleranceKm": float(max_distance_km),
    }
    try:
        event_time = _parse_datetime(origin_time.replace("T", " ").replace("Z", ""))
        if event_time is None:
            # Accept ISO strings that include fractional seconds or timezone offsets.
            raw = origin_time.strip().replace("Z", "+00:00")
            event_time = datetime.fromisoformat(raw)
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=timezone.utc)
            event_time = event_time.astimezone(timezone.utc)
        lat = float(latitude)
        lon = float(longitude)
        if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Coordenadas del evento no válidas")
    except Exception as exc:
        return {**base, "status": "invalid_input", "message": str(exc)[:180]}

    rows, fetched_at, catalog_error = _get_catalog()
    base["catalogFetchedAtUTC"] = fetched_at
    if catalog_error:
        return {**base, "status": "source_unavailable", "message": catalog_error}

    candidates = []
    for row in rows:
        try:
            row_time = datetime.fromisoformat(row["originTime"].replace("Z", "+00:00"))
            delta = abs((row_time - event_time).total_seconds())
            distance = _haversine_km(lat, lon, float(row["latitude"]), float(row["longitude"]))
        except Exception:
            continue
        if delta <= max_time_seconds and distance <= max_distance_km:
            candidates.append((delta, distance, row))
    if not candidates:
        return {**base, "status": "not_found", "message": (
            "Sin coincidencia en el catálogo W-phase del CSN dentro de las tolerancias "
            f"de ±{max_time_seconds:.0f} s y {max_distance_km:.0f} km. Mww no se estima a partir de Brune."
        )}

    candidates.sort(key=lambda item: (item[0] / max_time_seconds) ** 2 + (item[1] / max_distance_km) ** 2)
    delta, distance, match = candidates[0]
    detail, detail_error = _get_detail(match["detailUrl"])
    if not detail:
        return {
            **base,
            "status": "detail_unavailable",
            "matchedEventOriginUTC": match["originTime"],
            "matchTimeDifferenceSeconds": round(delta, 2),
            "matchDistanceKm": round(distance, 1),
            "detailUrl": match["detailUrl"],
            "message": detail_error or "No se obtuvo la solución W-phase publicada.",
        }

    return {
        **base,
        "value": round(float(detail["value"]), 2),
        "status": "catalog_match",
        "preferredEligible": True,
        "matchedEventOriginUTC": match["originTime"],
        "matchTimeDifferenceSeconds": round(delta, 2),
        "matchDistanceKm": round(distance, 1),
        "catalogHypocenter": {
            "latitude": match["latitude"],
            "longitude": match["longitude"],
            "depthKm": match["depthKm"],
        },
        "centroid": {
            "latitude": detail["centroidLatitude"],
            "longitude": detail["centroidLongitude"],
            "depthKm": detail["centroidDepthKm"],
        },
        "solutionCreatedUTC": detail["solutionCreatedUTC"],
        "detailUrl": match["detailUrl"],
        "message": "Mww obtenido de una solución W-phase publicada por el CSN y asociada por tiempo y ubicación. No fue calculado por SismoAnálisis Chile.",
        "warning": "Comprueba la coincidencia espacio-temporal y la revisión publicada por el CSN. La ficha puede actualizarse después de la primera solución.",
    }


def get_csn_wphase_catalog_status() -> dict[str, Any]:
    rows, fetched_at, error = _get_catalog()
    if error:
        return {
            "ok": False, "source": "Centro Sismológico Nacional",
            "sourceUrl": CSN_WPHASE_URL, "error": error,
            "catalogEvents": 0, "fetchedAtUTC": fetched_at,
        }
    newest = max((row["originTime"] for row in rows), default=None)
    newest_age_days = None
    if newest:
        try:
            newest_dt = datetime.fromisoformat(newest.replace("Z", "+00:00"))
            newest_age_days = max(0.0, (datetime.now(timezone.utc) - newest_dt).total_seconds() / 86400.0)
        except Exception:
            newest_age_days = None
    stale = newest_age_days is not None and newest_age_days > 30
    return {
        "ok": True, "source": "Centro Sismológico Nacional",
        "sourceUrl": CSN_WPHASE_URL, "catalogEvents": len(rows),
        "newestEventOriginUTC": newest,
        "newestEventAgeDays": round(newest_age_days, 1) if newest_age_days is not None else None,
        "catalogMayBeStale": stale,
        "fetchedAtUTC": fetched_at,
        "note": "El catálogo contiene soluciones W-phase publicadas; no es un servicio de inversión en tiempo real." + (" El evento más reciente del listado tiene más de 30 días; no debe asumirse cobertura completa de eventos recientes." if stale else ""),
    }
