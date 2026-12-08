from __future__ import annotations

import io
import math
import os
import re
import json
import time
import queue
import socket
import asyncio
import threading
from datetime import datetime, timedelta, timezone
from typing import Any
from pathlib import Path
from xml.etree import ElementTree as ET
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import requests
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

CSN_BASE = "https://eew.csn.uchile.cl/fdsnws"
STATION_URL = f"{CSN_BASE}/station/1/query"
DATASELECT_URL = f"{CSN_BASE}/dataselect/1/query"
AVAILABILITY_URL = f"{CSN_BASE}/availability/1/query"
HTTP = requests.Session()
HTTP.headers.update({"User-Agent": "SismoAnalisisChile/monitor"})
BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="SismoAnálisis Chile")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

from magnitude import estimate_ml, estimate_brune_mw, aggregate_brune_results, wood_anderson_amplitude_mm, select_magnitude_branch, select_preferred_magnitude
from csn_wphase import lookup_csn_mww
from pyocto_engine import associate_with_pyocto, engine_status as seismic_engine_status, PyOctoUnavailable


class ChannelSelection(BaseModel):
    channel: str
    location: str = ""
    sampleRate: float | None = None


class StationSelection(BaseModel):
    network: str
    station: str
    latitude: float
    longitude: float
    elevation: float = 0
    channels: list[ChannelSelection] = Field(min_length=1, max_length=20)


class AnalyzeRequest(BaseModel):
    start: str
    end: str
    stations: list[StationSelection] = Field(min_length=1, max_length=12)
    filterLow: float = Field(default=0.5, ge=0.05, le=20)
    filterHigh: float = Field(default=10.0, ge=0.2, le=40)


class AvailabilityRequest(BaseModel):
    start: str
    end: str
    stations: list[StationSelection] = Field(min_length=1, max_length=12)


class PickInput(BaseModel):
    network: str
    station: str
    latitude: float
    longitude: float
    elevation: float = 0
    phase: str
    time: str
    source: str = "manual"
    confirmed: bool = False


class LocateRequest(BaseModel):
    picks: list[PickInput] = Field(min_length=3, max_length=120)
    model: str = "iasp91"


class MonitorCycleRequest(BaseModel):
    """A short polling window requested by an active browser monitor session."""
    start: str
    end: str
    stations: list[StationSelection] = Field(min_length=2, max_length=48)
    filterLow: float = Field(default=0.5, ge=0.05, le=20)
    filterHigh: float = Field(default=10.0, ge=0.2, le=40)


class MonitorLocateRequest(BaseModel):
    """Experimental automatic location from unconfirmed network picks."""
    # Two stations with P on both and at least one S are enough for the
    # explicitly low-confidence, fixed-depth preliminary solution.
    picks: list[PickInput] = Field(min_length=3, max_length=120)
    model: str = "iasp91"


def parse_utc(value: str) -> datetime:
    try:
        v = value.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception as exc:
        raise HTTPException(400, f"Fecha UTC no válida: {value}") from exc


def _predict_s_arrival_epoch(taup_model, origin_epoch: float, source_depth_km: float,
                             source_latitude: float, source_longitude: float,
                             station_latitude: float, station_longitude: float) -> float | None:
    """Predict the first local/regional S arrival using the selected TauP model.

    This is used only to window amplitudes/spectra when a station contributed a
    P pick but its S detector did not produce a reliable observed pick. It is
    explicitly not inserted into the event's observed phase-pick list.
    """
    try:
        from obspy.geodetics import locations2degrees
        distance_deg = locations2degrees(
            float(source_latitude), float(source_longitude),
            float(station_latitude), float(station_longitude),
        )
        arrivals = taup_model.get_travel_times(
            source_depth_in_km=max(0.1, float(source_depth_km)),
            distance_in_degree=float(distance_deg), phase_list=["S", "Sn", "Sg"],
        )
        valid = [float(arrival.time) for arrival in arrivals
                 if math.isfinite(float(arrival.time)) and float(arrival.time) >= 0]
        return float(origin_epoch) + min(valid) if valid else None
    except Exception:
        return None


def iso_utc(value: Any) -> str:
    if hasattr(value, "datetime"):
        value = value.datetime
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return str(value)


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def child_text(element: ET.Element, name: str, default: str = "") -> str:
    for child in list(element):
        if local_name(child.tag) == name and child.text:
            return child.text.strip()
    return default


def fdsn_get(url: str, params: dict[str, Any], timeout: int = 45) -> requests.Response:
    try:
        response = HTTP.get(url, params=params, timeout=timeout)
    except requests.RequestException as exc:
        raise HTTPException(502, f"No fue posible conectar con el servicio del CSN: {exc}") from exc
    if response.status_code == 204 or not response.content:
        raise HTTPException(404, "El CSN no devolvió datos para los filtros y el intervalo seleccionados.")
    if response.status_code >= 400:
        detail = response.text[:800] if response.text else f"HTTP {response.status_code}"
        raise HTTPException(502, f"Respuesta del servicio CSN: {detail}")
    return response


@app.get("/")
def home():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/ready")
def ready():
    """Cheap local readiness probe; never waits on external CSN services."""
    return {
        "ok": True,
        "app": "SismoAnálisis Chile",
                "ready": True,
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


@app.get("/api/health")
def health():
    """Fast local health endpoint suitable for Render health checks."""
    return {
        "ok": True,
        "app": "SismoAnálisis Chile",
                "ready": True,
        "sourceChecks": "not-run",
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


@app.get("/api/health/sources")
def health_sources():
    """Optional diagnostic that checks CSN services; not used by Render readiness."""
    targets = {
        "station": f"{CSN_BASE}/station/1/version",
        "dataselect": f"{CSN_BASE}/dataselect/1/version",
        "availability": f"{CSN_BASE}/availability/1/version",
    }

    def probe(name: str, url: str):
        try:
            response = requests.get(url, timeout=5, headers={"User-Agent": "SismoAnalisisChile/monitor"})
            return name, {
                "ok": response.status_code == 200,
                "httpStatus": response.status_code,
                "serviceVersion": response.text.strip()[:80] if response.status_code == 200 else None,
                "error": None if response.status_code == 200 else f"HTTP {response.status_code}",
            }
        except requests.RequestException as exc:
            return name, {"ok": False, "httpStatus": None, "serviceVersion": None, "error": str(exc)[:180]}

    checks: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for name, result in pool.map(lambda item: probe(*item), targets.items()):
            checks[name] = result
    seedlink_check = {
        "ok": False, "host": SEEDLINK_HOST, "port": SEEDLINK_PORT,
        "note": "Prueba TCP del endpoint candidato; no confirma que el CSN ofrezca acceso SeedLink externo.",
    }
    try:
        with socket.create_connection((SEEDLINK_HOST, SEEDLINK_PORT), timeout=2.5):
            seedlink_check["ok"] = True
            seedlink_check["message"] = "Conexión TCP aceptada; aún debe verificarse la entrega de paquetes y suscripciones."
    except OSError as exc:
        seedlink_check["error"] = str(exc)[:180]
    checks["seedlinkCandidate"] = seedlink_check
    return {
        "ok": True,
        "app": "SismoAnálisis Chile",
        "source": "CSN FDSN Web Services + prueba TCP SeedLink candidata",
        "csnConnected": checks["station"]["ok"] and checks["dataselect"]["ok"],
        "services": checks,
        "station_service": STATION_URL,
        "dataselect_service": DATASELECT_URL,
        "availability_service": AVAILABILITY_URL,
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


@app.get("/api/diagnostics/engines")
def diagnostics_engines():
    """Report actual installed scientific backends; does not infer availability."""
    status = seismic_engine_status()
    pipeline_ready = bool(status.get("pipelineReady"))
    return {
        "ok": pipeline_ready,
        "pipelineReady": pipeline_ready,
        "associationStopped": not bool(status.get("association", {}).get("available")),
        "pipeline": status.get("automaticPipeline"),
        "engines": status,
        "utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }


@app.get("/api/magnitude/wphase/status")
def wphase_catalog_status():
    """Optional diagnostic for the CSN W-phase/Mww public catalogue."""
    from csn_wphase import get_csn_wphase_catalog_status
    return get_csn_wphase_catalog_status()


@app.get("/api/stations")
def stations(
    minlatitude: float = -57,
    maxlatitude: float = -17,
    minlongitude: float = -110,
    maxlongitude: float = -65,
    channel: str = "HH?",
    network: str = "*",
):
    if not (-90 <= minlatitude < maxlatitude <= 90 and -180 <= minlongitude < maxlongitude <= 180):
        raise HTTPException(400, "Los límites geográficos no son válidos.")
    if channel not in {"HH?", "BH?", "HN?", "EH?", "LH?"}:
        raise HTTPException(400, "Familia de canales no admitida.")
    params = {
        "format": "xml",
        "level": "channel",
        "network": network,
        "channel": channel,
        "minlatitude": minlatitude,
        "maxlatitude": maxlatitude,
        "minlongitude": minlongitude,
        "maxlongitude": maxlongitude,
        "includerestricted": "false",
    }
    response = fdsn_get(STATION_URL, params, timeout=60)
    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise HTTPException(502, "El servicio de estaciones devolvió un XML que no se pudo interpretar.") from exc

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for net in root.iter():
        if local_name(net.tag) != "Network":
            continue
        net_code = net.attrib.get("code", "")
        for sta in list(net):
            if local_name(sta.tag) != "Station":
                continue
            sta_code = sta.attrib.get("code", "")
            sta_lat = float(child_text(sta, "Latitude", "nan"))
            sta_lon = float(child_text(sta, "Longitude", "nan"))
            sta_ele = float(child_text(sta, "Elevation", "0"))
            key = (net_code, sta_code)
            item = found.setdefault(key, {
                "network": net_code,
                "station": sta_code,
                "latitude": sta_lat,
                "longitude": sta_lon,
                "elevation": sta_ele,
                "channels": [],
            })
            for ch in list(sta):
                if local_name(ch.tag) != "Channel":
                    continue
                code = ch.attrib.get("code", "")
                if not code:
                    continue
                try:
                    ch_lat = float(child_text(ch, "Latitude", str(sta_lat)))
                    ch_lon = float(child_text(ch, "Longitude", str(sta_lon)))
                except ValueError:
                    ch_lat, ch_lon = sta_lat, sta_lon
                try:
                    sample_rate = float(child_text(ch, "SampleRate", "nan"))
                except ValueError:
                    sample_rate = None
                has_response = any(local_name(n.tag) == "Response" for n in list(ch))
                item["channels"].append({
                    "channel": code,
                    "location": ch.attrib.get("locationCode", ""),
                    "sampleRate": sample_rate if sample_rate and math.isfinite(sample_rate) else None,
                    "response": has_response,
                    "latitude": ch_lat,
                    "longitude": ch_lon,
                })
    result = [v for v in found.values() if v["channels"] and math.isfinite(v["latitude"]) and math.isfinite(v["longitude"])]
    result.sort(key=lambda x: (x["network"], x["station"]))
    return {"count": len(result), "stations": result, "source": STATION_URL, "channelFamily": channel}


def fetch_station_inventory(station: StationSelection, channels: list[ChannelSelection], start: str, end: str):
    channel_codes = ",".join(sorted({c.channel for c in channels}))
    locations = ",".join(sorted({c.location if c.location else "--" for c in channels}))
    params = {
        "format": "xml",
        "level": "response",
        "network": station.network,
        "station": station.station,
        "location": locations,
        "channel": channel_codes,
        "starttime": start,
        "endtime": end,
        "includerestricted": "false",
    }
    try:
        r = HTTP.get(STATION_URL, params=params, timeout=40)
        if r.status_code >= 400 or not r.content:
            return None
        from obspy import read_inventory
        return read_inventory(io.BytesIO(r.content), format="STATIONXML")
    except Exception:
        return None


def request_waveform(station: StationSelection, channels: list[ChannelSelection], start: str, end: str) -> bytes:
    # One explicit bulk-selection row per channel avoids ambiguous cross-products
    # between comma-separated location/channel lists and makes the request auditable.
    lines = []
    for ch in channels:
        loc = ch.location if ch.location else "--"
        lines.append(f"{station.network} {station.station} {loc} {ch.channel} {start} {end}")
    try:
        response = HTTP.post(DATASELECT_URL, data="\n".join(lines), headers={"Content-Type": "text/plain"}, timeout=90)
    except requests.RequestException as exc:
        raise RuntimeError(f"Fallo al descargar MiniSEED: {exc}") from exc
    if response.status_code == 204 or not response.content:
        raise RuntimeError("Sin datos MiniSEED en ese intervalo.")
    if response.status_code >= 400:
        raise RuntimeError(f"CSN respondió HTTP {response.status_code}: {response.text[:300]}")
    return response.content


def aic_refine(data: np.ndarray, sample_rate: float, trigger_index: int) -> int:
    """Refine a trigger near its STA/LTA onset using a local AIC minimum."""
    half_window = max(8, int(1.25 * sample_rate))
    left = max(0, trigger_index - half_window)
    right = min(len(data), trigger_index + half_window)
    min_side = max(5, int(0.12 * sample_rate))
    if right - left < 2 * min_side + 3:
        return trigger_index
    segment = np.asarray(data[left:right], dtype=np.float64)
    prefix = np.concatenate(([0.0], np.cumsum(segment)))
    prefix2 = np.concatenate(([0.0], np.cumsum(segment * segment)))
    best_idx, best_value = trigger_index, float("inf")
    for k in range(min_side, len(segment) - min_side):
        n1, n2 = k, len(segment) - k
        v1 = max((prefix2[k] - prefix[k] ** 2 / n1) / n1, 1e-14)
        v2 = max(((prefix2[-1] - prefix2[k]) - (prefix[-1] - prefix[k]) ** 2 / n2) / n2, 1e-14)
        value = n1 * math.log(v1) + n2 * math.log(v2)
        if value < best_value:
            best_value, best_idx = value, left + k
    # The local AIC minimum can drift to a window edge on emergent/noisy arrivals.
    if abs(best_idx - trigger_index) > half_window * 0.9:
        return trigger_index
    return best_idx


def detect_candidate(trace, phase: str):
    """Return an explicitly unconfirmed candidate, never a definitive phase pick."""
    try:
        from obspy.signal.trigger import classic_sta_lta, trigger_onset
        data = np.asarray(trace.data, dtype=np.float64)
        sr = float(trace.stats.sampling_rate)
        if len(data) < int(sr * 8) or sr < 2:
            return None
        data = np.nan_to_num(data)
        sta = max(1, int(0.5 * sr))
        lta = max(sta + 1, int(8.0 * sr))
        if len(data) <= lta + 2:
            return None
        cft = classic_sta_lta(data, sta, lta)
        triggers = trigger_onset(cft, 3.5, 1.4)
        candidates = []
        min_onset = int(sr * 1.0)
        for on, off in triggers:
            if on <= min_onset or off <= on:
                continue
            peak = float(np.max(cft[on:min(off + 1, len(cft))]))
            if not math.isfinite(peak) or peak < 3.5:
                continue
            refined = aic_refine(data, sr, int(on))
            when = trace.stats.starttime + (float(refined) / sr)
            candidates.append((peak, when))
        if not candidates:
            return None
        # Prefer the first credible onset in the window, not the largest later
        # coda or secondary pulse. The operator still has to validate this pick.
        peak, when = min(candidates, key=lambda item: item[1])
        return {
            "phase": phase,
            "time": iso_utc(when),
            "score": round(min(max((peak - 2.5) / 10.0, 0.05), 0.99), 2),
            "source": "auto",
            "confirmed": False,
            "method": "STA/LTA + refinamiento AIC local",
            "channel": str(trace.stats.channel),
            "candidateRatio": round(float(peak), 2),
        }
    except Exception:
        return None


def detect_recent_candidate(
    trace,
    phase: str,
    recent_seconds: float = 180.0,
    sta_seconds: float = 0.5,
    lta_seconds: float = 8.0,
    trigger_on: float = 2.8,
    trigger_off: float = 1.1,
):
    """Detect a recent STA/LTA onset using cumulative mean-square windows.

    This routine returns an unconfirmed phase candidate. It deliberately lets
    unexpected processing exceptions propagate to the monitor worker, which
    emits a visible processing_warning instead of silently hiding failures.
    """
    data = np.asarray(trace.data, dtype=np.float64)
    sr = float(trace.stats.sampling_rate)
    sta_seconds = float(sta_seconds)
    lta_seconds = float(lta_seconds)
    trigger_on = float(trigger_on)
    trigger_off = float(trigger_off)
    recent_seconds = float(recent_seconds)
    if not all(math.isfinite(v) for v in (sr, sta_seconds, lta_seconds, trigger_on, trigger_off, recent_seconds)):
        return None
    if sr < 2 or sta_seconds <= 0 or lta_seconds <= sta_seconds or trigger_off >= trigger_on:
        return None
    if len(data) < int(math.ceil(sr * (lta_seconds + 2.0))):
        return None
    data = np.nan_to_num(data, nan=0.0, posinf=0.0, neginf=0.0)
    sta_n = max(1, int(round(sta_seconds * sr)))
    lta_n = max(sta_n + 1, int(round(lta_seconds * sr)))
    if len(data) <= lta_n + 2:
        return None

    # Fast sliding mean-square windows from a cumulative energy array.
    energy = np.square(data, dtype=np.float64)
    cumulative = np.concatenate(([0.0], np.cumsum(energy, dtype=np.float64)))
    ends = np.arange(lta_n - 1, len(data), dtype=np.int64)
    sta_starts = np.maximum(0, ends - sta_n + 1)
    lta_starts = ends - lta_n + 1
    sta_mean = (cumulative[ends + 1] - cumulative[sta_starts]) / sta_n
    lta_mean = (cumulative[ends + 1] - cumulative[lta_starts]) / lta_n
    ratio = np.zeros(len(data), dtype=np.float64)
    ratio[ends] = sta_mean / np.maximum(lta_mean, 1e-18)
    ratio = np.nan_to_num(ratio, nan=0.0, posinf=0.0, neginf=0.0)

    # Hysteresis avoids turning a single long transient into many detections.
    intervals: list[tuple[int, int, float]] = []
    active = False
    onset = 0
    peak = 0.0
    for idx in range(lta_n - 1, len(data)):
        value = float(ratio[idx])
        if not active and value >= trigger_on:
            active = True
            onset = idx
            peak = value
        elif active:
            if value > peak:
                peak = value
            if value <= trigger_off:
                intervals.append((onset, idx, peak))
                active = False
    if active:
        intervals.append((onset, len(data) - 1, peak))

    end_time = trace.stats.endtime
    try:
        min_recent = end_time - recent_seconds  # ObsPy UTCDateTime
    except TypeError:
        min_recent = end_time - timedelta(seconds=recent_seconds)
    min_onset = max(lta_n, int(sr * 1.0))
    candidates = []
    for onset_idx, offset_idx, peak_ratio in intervals:
        if onset_idx <= min_onset or offset_idx <= onset_idx or peak_ratio < trigger_on:
            continue
        refined = aic_refine(data, sr, int(onset_idx))
        offset_seconds = float(refined) / sr
        try:
            when = trace.stats.starttime + offset_seconds
        except TypeError:
            when = trace.stats.starttime + timedelta(seconds=offset_seconds)
        if min_recent <= when <= end_time:
            candidates.append((float(peak_ratio), when, refined))
    if not candidates:
        return None
    # The first credible onset is the useful arrival pick. Selecting the latest
    # trigger repeatedly drifts toward coda/noise and makes network moveout incoherent.
    # Keep the earliest onset; the network associator, not trigger strength alone,
    # decides whether it belongs to an event.
    peak_ratio, when, refined = min(candidates, key=lambda item: item[1])
    return {
        "phase": phase,
        "time": iso_utc(when),
        "score": round(min(max((peak_ratio - trigger_on) / max(1.0, trigger_on * 2.0), 0.05), 0.99), 2),
        "source": "auto",
        "confirmed": False,
        "method": "STA/LTA acumulativo + refinamiento AIC · ventana móvil",
        "channel": str(trace.stats.channel),
        "candidateRatio": round(float(peak_ratio), 2),
        "triggerOn": trigger_on,
        "triggerOff": trigger_off,
    }


def downsample(data: np.ndarray, max_points: int = 1800) -> list[float]:
    """Min/max envelope decimation that preserves short peaks for display."""
    arr = np.nan_to_num(np.asarray(data, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    if arr.size <= max_points:
        return np.round(arr, 7).tolist()
    # Keep the local minimum and maximum of each display bucket. Sampling at
    # evenly spaced indices alone can completely miss a narrow seismic pulse.
    bucket_count = max(1, max_points // 2)
    edges = np.linspace(0, arr.size, bucket_count + 1, dtype=int)
    envelope = []
    for left, right in zip(edges[:-1], edges[1:]):
        if right <= left:
            continue
        chunk = arr[left:right]
        imin = int(np.argmin(chunk))
        imax = int(np.argmax(chunk))
        if imin <= imax:
            envelope.extend((chunk[imin], chunk[imax]))
        else:
            envelope.extend((chunk[imax], chunk[imin]))
    return np.round(np.asarray(envelope), 7).tolist()


@app.post("/api/analyze")
def analyze(payload: AnalyzeRequest):
    from obspy import read

    start_dt, end_dt = parse_utc(payload.start), parse_utc(payload.end)
    if end_dt <= start_dt:
        raise HTTPException(400, "El fin del intervalo debe ser posterior al inicio.")
    if (end_dt - start_dt).total_seconds() > 1800:
        raise HTTPException(400, "La primera versión admite ventanas de hasta 30 minutos por análisis para controlar el volumen de descarga.")
    if payload.filterHigh <= payload.filterLow:
        raise HTTPException(400, "La frecuencia superior debe ser mayor que la inferior.")

    start, end = iso_utc(start_dt), iso_utc(end_dt)
    results = []
    for station in payload.stations:
        try:
            raw = request_waveform(station, station.channels, start, end)
            stream = read(io.BytesIO(raw), format="MSEED")
            if len(stream) == 0:
                raise RuntimeError("El archivo MiniSEED no contiene trazas.")
            # CSN FDSN DataSelect may return complete records beyond the requested window.
            # Trim locally so the displayed trace and manual picks use the exact analysis interval.
            from obspy import UTCDateTime
            stream.trim(starttime=UTCDateTime(start_dt), endtime=UTCDateTime(end_dt),
                        pad=False, nearest_sample=False)
            stream = stream.split() if hasattr(stream, "split") else stream
            if not len(stream):
                raise RuntimeError("Los registros recibidos no intersectan la ventana UTC solicitada.")
            inventory = fetch_station_inventory(station, station.channels, start, end)
            processed = []
            response_flags = []
            response_errors = []
            for original in stream:
                tr = original.copy()
                if tr.stats.npts < 8:
                    continue
                tr.detrend("demean")
                tr.detrend("linear")
                nyquist = float(tr.stats.sampling_rate) / 2.0
                high = min(payload.filterHigh, nyquist * 0.85)
                low = min(payload.filterLow, high * 0.4)
                trace_response_removed = False
                response_error = None
                if inventory is not None:
                    # Build a valid pre-filter strictly below this trace's Nyquist frequency.
                    f1 = max(0.005, min(low * 0.25, nyquist * 0.03))
                    f2 = max(f1 * 1.5, min(low * 0.65, nyquist * 0.12))
                    f3 = min(max(high * 1.05, f2 * 1.5), nyquist * 0.78)
                    f4 = min(max(high * 1.35, f3 * 1.08), nyquist * 0.92)
                    if f1 < f2 < f3 < f4 < nyquist:
                        try:
                            response_copy = tr.copy()
                            response_copy.taper(max_percentage=0.05, type="cosine")
                            response_copy.remove_response(
                                inventory=inventory,
                                output="VEL",
                                pre_filt=(f1, f2, f3, f4),
                                water_level=60,
                                taper=False,
                            )
                            tr = response_copy
                            trace_response_removed = True
                        except Exception as exc:
                            response_error = str(exc)[:180]
                    else:
                        response_error = "Frecuencia de Nyquist insuficiente para una corrección estable."
                else:
                    response_error = "No se obtuvo StationXML para esta estación/canal."
                response_flags.append(trace_response_removed)
                if high > low > 0:
                    try:
                        tr.filter("bandpass", freqmin=low, freqmax=high, corners=4, zerophase=True)
                    except Exception as exc:
                        raise RuntimeError(f"No se pudo aplicar el filtro {low:.3f}-{high:.3f} Hz: {exc}") from exc
                if tr.stats.npts:
                    processed.append((tr, trace_response_removed, response_error))
                    if response_error:
                        response_errors.append({"channel": str(tr.stats.channel), "message": response_error})

            response_removed = bool(response_flags) and all(response_flags)
            traces_payload = []
            p_candidates = []
            s_candidates = []
            max_amp = 0.0
            for tr, trace_response_removed, response_error in processed:
                data = np.asarray(tr.data, dtype=np.float64)
                if data.size == 0:
                    continue
                amplitude = float(np.nanmax(np.abs(data)))
                max_amp = max(max_amp, amplitude)
                comp = str(tr.stats.channel)[-1:].upper()
                item = {
                    "id": f"{station.network}.{station.station}.{tr.stats.location}.{tr.stats.channel}",
                    "channel": str(tr.stats.channel),
                    "location": str(tr.stats.location or ""),
                    "start": iso_utc(tr.stats.starttime),
                    "end": iso_utc(tr.stats.endtime),
                    "sampleRate": float(tr.stats.sampling_rate),
                    "npts": int(tr.stats.npts),
                    "amplitude": amplitude,
                    "units": "m/s" if trace_response_removed else "cuentas",
                    "responseRemoved": trace_response_removed,
                    "responseError": response_error,
                    "component": comp,
                    "samples": downsample(data),
                }
                traces_payload.append(item)
                if comp == "Z":
                    candidate = detect_candidate(tr, "P")
                    if candidate:
                        p_candidates.append(candidate)
                elif comp in {"N", "E", "1", "2"}:
                    candidate = detect_candidate(tr, "S")
                    if candidate:
                        s_candidates.append(candidate)

            # These are suggestions only. The interface requires explicit human confirmation.
            def best(candidates):
                return max(candidates, key=lambda c: c.get("score", 0)) if candidates else None

            p_pick = best(p_candidates)
            s_pool = s_candidates
            if p_pick:
                p_ms = datetime.fromisoformat(p_pick["time"].replace("Z", "+00:00")).timestamp()
                s_pool = [c for c in s_candidates if 0.8 <= datetime.fromisoformat(c["time"].replace("Z", "+00:00")).timestamp() - p_ms <= 180]
            s_pick = best(s_pool) if p_pick else None
            picks = [p for p in (p_pick, s_pick) if p]
            results.append({
                "network": station.network,
                "station": station.station,
                "latitude": station.latitude,
                "longitude": station.longitude,
                "elevation": station.elevation,
                "traces": traces_payload,
                "picks": picks,
                "responseRemoved": response_removed,
                "responseStatus": "complete" if response_removed else ("partial" if any(response_flags) else "not_removed"),
                "responseErrors": response_errors,
                "units": "m/s" if response_removed else "cuentas / mixtas",
                "maxAmplitude": max_amp,
                "traceCount": len(traces_payload),
                "status": "ok" if traces_payload else "empty",
            })
        except Exception as exc:
            results.append({
                "network": station.network,
                "station": station.station,
                "latitude": station.latitude,
                "longitude": station.longitude,
                "elevation": station.elevation,
                "traces": [], "picks": [], "responseRemoved": False,
                "status": "error", "error": str(exc),
            })
    successful = sum(1 for r in results if r["status"] == "ok")
    return {
        "start": start,
        "end": end,
        "stations": results,
        "successfulStations": successful,
        "requestedStations": len(results),
        "note": "El MiniSEED se recortó localmente a la ventana solicitada. Las propuestas STA/LTA+AIC son candidatas no confirmadas: valida cada llegada antes de localizar. La respuesta instrumental se elimina por traza solo si el StationXML permite una corrección estable.",
    }


def _monitor_station_cycle(station: StationSelection, start: str, end: str,
                           filter_low: float, filter_high: float) -> dict[str, Any]:
    """Analyze one short FDSN window; return only tentative P/S picks and QA."""
    from obspy import read, UTCDateTime

    selection_lines = []
    for channel in station.channels:
        location = channel.location if channel.location else "--"
        selection_lines.append(f"{station.network} {station.station} {location} {channel.channel} {start} {end}")
    try:
        response = requests.post(
            DATASELECT_URL,
            data="\n".join(selection_lines),
            headers={"Content-Type": "text/plain", "User-Agent": "SismoAnalisisChile/monitor"},
            timeout=25,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"No fue posible consultar FDSN DataSelect: {exc}") from exc
    if response.status_code == 204 or not response.content:
        raise RuntimeError("El CSN no devolvió muestras para esta ventana.")
    if response.status_code >= 400:
        raise RuntimeError(f"CSN HTTP {response.status_code}: {response.text[:220]}")
    stream = read(io.BytesIO(response.content), format="MSEED")
    if not len(stream):
        raise RuntimeError("El registro MiniSEED está vacío.")
    stream.trim(starttime=UTCDateTime(start), endtime=UTCDateTime(end),
                pad=False, nearest_sample=False)
    stream = stream.split()
    if not len(stream):
        raise RuntimeError("No hay muestras dentro de la ventana solicitada.")

    p_candidates: list[dict[str, Any]] = []
    s_candidates: list[dict[str, Any]] = []
    trace_count = 0
    peak_amplitude = 0.0
    used_channels: list[str] = []
    for original in stream:
        tr = original.copy()
        if tr.stats.npts < 8 or float(tr.stats.sampling_rate) < 2:
            continue
        component = str(tr.stats.channel)[-1:].upper()
        if component not in {"Z", "N", "E", "1", "2"}:
            continue
        tr.detrend("demean")
        tr.detrend("linear")
        nyquist = float(tr.stats.sampling_rate) / 2.0
        high = min(filter_high, nyquist * 0.85)
        low = min(filter_low, high * 0.4)
        if high <= low:
            continue
        try:
            tr.filter("bandpass", freqmin=low, freqmax=high, corners=3, zerophase=True)
        except Exception:
            continue
        data = np.asarray(tr.data, dtype=np.float64)
        if not data.size:
            continue
        trace_count += 1
        used_channels.append(str(tr.stats.channel))
        peak_amplitude = max(peak_amplitude, float(np.nanmax(np.abs(data))))
        candidate = detect_candidate(tr, "P" if component == "Z" else "S")
        if candidate:
            (p_candidates if component == "Z" else s_candidates).append(candidate)

    def choose(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not candidates:
            return None
        # If two horizontal components trigger, retain the earliest candidate.
        return min(candidates, key=lambda item: item["time"])

    p_pick = choose(p_candidates)
    s_pick = choose(s_candidates)
    picks: list[dict[str, Any]] = []
    if p_pick:
        picks.append({**p_pick, "network": station.network, "station": station.station,
                      "latitude": station.latitude, "longitude": station.longitude,
                      "elevation": station.elevation})
    if s_pick and p_pick:
        p_seconds = parse_utc(p_pick["time"]).timestamp()
        s_seconds = parse_utc(s_pick["time"]).timestamp()
        # S must follow P at the same site; this is a basic plausibility screen,
        # not a phase classifier or an event association algorithm.
        if 0.8 <= s_seconds - p_seconds <= 180:
            picks.append({**s_pick, "network": station.network, "station": station.station,
                          "latitude": station.latitude, "longitude": station.longitude,
                          "elevation": station.elevation})

    return {
        "network": station.network,
        "station": station.station,
        "latitude": station.latitude,
        "longitude": station.longitude,
        "traceCount": trace_count,
        "channelsUsed": sorted(set(used_channels)),
        "peakAmplitudeCounts": peak_amplitude if trace_count else None,
        "status": "candidate" if picks else ("quiet" if trace_count else "empty"),
        "picks": picks,
    }


@app.post("/api/monitor/cycle")
def monitor_cycle(payload: MonitorCycleRequest):
    """Run exactly one poll cycle. The browser schedules the next cycle after this returns."""
    start_dt, end_dt = parse_utc(payload.start), parse_utc(payload.end)
    duration = (end_dt - start_dt).total_seconds()
    if duration < 20 or duration > 300:
        raise HTTPException(400, "La ventana de monitoreo debe estar entre 20 y 300 segundos.")
    if payload.filterHigh <= payload.filterLow:
        raise HTTPException(400, "La frecuencia superior debe ser mayor que la inferior.")

    start, end = iso_utc(start_dt), iso_utc(end_dt)
    results: list[dict[str, Any]] = []
    # Bound concurrency and station count to keep resource and request pressure modest on Render Free.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(_monitor_station_cycle, station, start, end,
                        payload.filterLow, payload.filterHigh)
            for station in payload.stations
        ]
        for station, future in zip(payload.stations, futures):
            try:
                results.append(future.result(timeout=80))
            except Exception as exc:
                message = str(exc)[:220]
                no_data = "no devolvió muestras" in message.lower() or "no hay muestras" in message.lower()
                results.append({
                    "network": station.network, "station": station.station,
                    "latitude": station.latitude, "longitude": station.longitude,
                    "traceCount": 0, "channelsUsed": [], "peakAmplitudeCounts": None,
                    "status": "empty" if no_data else "error",
                    "error": message, "picks": [],
                })

    all_picks = [pick for row in results for pick in row.get("picks", [])]
    return {
        "window": {"start": start, "end": end},
        "completedAtUTC": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "requestedStations": len(results),
        "stationsWithData": sum(1 for row in results if row["traceCount"] > 0),
        "stationsWithCandidates": sum(1 for row in results if row["status"] == "candidate"),
        "stationsWithErrors": sum(1 for row in results if row["status"] == "error"),
        "picks": all_picks,
        "stations": results,
        "method": "STA/LTA + AIC sobre ventanas cortas; amplitudes en cuentas instrumentales",
        "warning": "Las detecciones son candidatas experimentales. No confirman un sismo ni permiten estimar magnitud.",
    }


@app.post("/api/monitor/locate")
def monitor_locate(payload: MonitorLocateRequest):
    """Try a preliminary solution from automatic picks, including P-only networks."""
    if any(p.source != "auto" for p in payload.picks):
        raise HTTPException(400, "Este cálculo admite únicamente candidatos automáticos del monitor.")
    unique_stations = {(p.network, p.station) for p in payload.picks}
    p_count = sum(1 for p in payload.picks if p.phase.upper() == "P")
    s_count = sum(1 for p in payload.picks if p.phase.upper() == "S")
    eligible = (len(unique_stations) == 2 and p_count >= 2 and s_count >= 1) or (len(unique_stations) >= 3 and p_count >= 3)
    if not eligible:
        raise HTTPException(400, "Se requieren P en dos estaciones y al menos una S, o P en tres o más estaciones para una solución de profundidad fijada.")
    internal_picks = []
    for pick in payload.picks:
        row = pick.model_dump() if hasattr(pick, "model_dump") else pick.dict()
        row["confirmed"] = True
        internal_picks.append(PickInput(**row))
    result = locate_solution(internal_picks, payload.model)
    result["automatic"] = True
    result["reviewStatus"] = "Candidato experimental no revisado"
    result["warning"] = (
        "Localización automática experimental basada en STA/LTA + AIC. "
        "Cuando la profundidad está fijada, la coordenada horizontal y el origen son preliminares; "
        "requiere revisión sismológica y no constituye una localización oficial."
    )
    result["eligibleForReview"] = bool(
        result.get("converged") and result.get("rmsSeconds", 999) <= 5.0
        and -60.0 <= result.get("latitude", 999) <= -15.0
        and -115.0 <= result.get("longitude", 999) <= -65.0
    )
    return result


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    a1, a2 = math.radians(lat1), math.radians(lat2)
    dlat, dlon = math.radians(lat2-lat1), math.radians(lon2-lon1)
    h = math.sin(dlat/2)**2 + math.cos(a1)*math.cos(a2)*math.sin(dlon/2)**2
    return 2*r*math.asin(min(1.0, math.sqrt(max(0.0, h))))


def locate_solution(picks: list[PickInput], model_name: str, initial_guess: dict[str, Any] | None = None):
    """Robust preliminary locator.

    * 2 stations: P at both and at least one observed S; depth fixed to 10 km.
    * 3+ stations with P only: depth fixed to 10 km; solve lat/lon/origin.
    * 3+ stations with at least three independent S picks: attempt free-depth solution.

    Fixed-depth solutions are explicitly preliminary. A depth value is still
    returned so the map and magnitude pipeline can proceed, but it is not an
    independently resolved focal depth.
    """
    model_name = model_name.lower()
    if model_name not in {"iasp91", "ak135"}:
        raise HTTPException(400, "Modelo de velocidades no admitido. Usa iasp91 o ak135.")

    observations = []
    station_positions: dict[tuple[str, str], tuple[float, float, float]] = {}
    seen_arrivals = set()
    for pick in picks:
        phase = str(pick.phase).upper()
        if phase not in {"P", "S"}:
            raise HTTPException(400, f"Fase no válida: {pick.phase}")
        if not pick.confirmed:
            raise HTTPException(400, f"La llegada {phase} de {pick.network}.{pick.station} no está confirmada internamente.")
        if not (-90 <= pick.latitude <= 90 and -180 <= pick.longitude <= 180):
            raise HTTPException(400, f"Coordenadas inválidas para {pick.network}.{pick.station}.")
        key = (str(pick.network), str(pick.station))
        arrival_key = (*key, phase)
        if arrival_key in seen_arrivals:
            raise HTTPException(400, f"Hay más de una llegada {phase} para {pick.network}.{pick.station}.")
        seen_arrivals.add(arrival_key)
        station_positions[key] = (float(pick.latitude), float(pick.longitude), float(pick.elevation)/1000.0)
        observations.append({
            "time": parse_utc(pick.time).timestamp(), "phase": phase,
            "lat": float(pick.latitude), "lon": float(pick.longitude),
            "elev_km": float(pick.elevation)/1000.0,
            "network": key[0], "station": key[1], "source": pick.source,
        })

    unique_keys = list(station_positions)
    station_count = len(unique_keys)
    p_stations = { (o["network"], o["station"]) for o in observations if o["phase"] == "P" }
    s_rows = [o for o in observations if o["phase"] == "S"]
    s_stations = {(o["network"], o["station"]) for o in s_rows}
    p_rows = [o for o in observations if o["phase"] == "P"]
    if station_count < 2:
        raise HTTPException(400, "Se necesitan al menos dos estaciones independientes.")
    if station_count == 2:
        phases_by_station = {key: set() for key in unique_keys}
        for row in observations:
            phases_by_station[(row["network"], row["station"])].add(row["phase"])
        if len(p_stations) < 2 or not s_rows:
            raise HTTPException(400, "Con dos estaciones se requiere P en ambas y al menos una S observada.")
        # If both stations provide P and S, there are four independent arrival
        # observations for the four source parameters. Attempt a free-depth
        # solution, but retain a low-confidence grade because the two-station
        # azimuthal geometry is intrinsically weak. With only one observed S,
        # depth remains fixed to avoid reporting an unresolvable value.
        both_have_ps = all({"P", "S"}.issubset(phases_by_station[key]) for key in unique_keys)
        if both_have_ps and len(observations) >= 4:
            fixed_depth = False
            depth_reason = None
            minimum_observations = 4
        else:
            fixed_depth = True
            depth_reason = "Dos estaciones con menos de cuatro llegadas P/S observadas; profundidad fijada a 10 km por geometría insuficiente."
            minimum_observations = 3
    elif len(s_stations) < 3:
        if len(p_stations) < 3:
            raise HTTPException(400, "Sin cobertura suficiente de fases S se necesitan P en al menos tres estaciones para estimar epicentro y origen con profundidad fijada.")
        fixed_depth = True
        depth_reason = (
            "Profundidad fijada a 10 km: se requieren fases S observadas en al menos tres estaciones independientes "
            "para intentar una estimación de profundidad."
        )
        minimum_observations = 3
    else:
        if len(p_stations) < 3 or len(observations) < 6:
            raise HTTPException(400, "Para resolver profundidad libre se requieren al menos tres estaciones, seis llegadas y fases S observadas en tres estaciones.")
        fixed_depth = False
        depth_reason = None
        minimum_observations = 6
    if len(observations) < minimum_observations:
        raise HTTPException(400, f"Se necesitan al menos {minimum_observations} llegadas para esta geometría.")

    try:
        from obspy.taup import TauPyModel
        from scipy.optimize import least_squares
        taup = TauPyModel(model=model_name)
        taup_available = True
    except Exception:
        taup = None
        taup_available = False
        try:
            from scipy.optimize import least_squares
        except Exception as exc:
            raise HTTPException(503, f"No está disponible el optimizador de localización: {exc}") from exc

    center_lat = float(np.mean([v[0] for v in station_positions.values()]))
    center_lon = float(np.mean([v[1] for v in station_positions.values()]))
    min_sta_lat = min(v[0] for v in station_positions.values())
    max_sta_lat = max(v[0] for v in station_positions.values())
    min_sta_lon = min(v[1] for v in station_positions.values())
    max_sta_lon = max(v[1] for v in station_positions.values())
    # Chilean earthquakes may lie offshore of the network. Extend the source
    # search westward more than eastward rather than centering only on stations.
    lat_bounds = (max(-75.0, min_sta_lat - 5.0), min(-5.0, max_sta_lat + 5.0))
    lon_bounds = (max(-100.0, min_sta_lon - 8.0), min(-55.0, max_sta_lon + 4.0))
    if lat_bounds[0] >= lat_bounds[1] or lon_bounds[0] >= lon_bounds[1]:
        raise HTTPException(422, "La geometría de estaciones no permite definir límites de búsqueda.")

    def travel_seconds(lat: float, lon: float, depth: float, row: dict[str, Any]) -> float:
        distance_km = _haversine_km(lat, lon, row["lat"], row["lon"])
        if taup_available:
            try:
                from obspy.geodetics import locations2degrees
                dist_deg = locations2degrees(lat, lon, row["lat"], row["lon"])
                phase_list = ["P", "Pn", "Pg"] if row["phase"] == "P" else ["S", "Sn", "Sg"]
                arrivals = taup.get_travel_times(
                    source_depth_in_km=max(0.1, depth), distance_in_degree=float(dist_deg),
                    phase_list=phase_list,
                )
                valid = [float(a.time) for a in arrivals if math.isfinite(float(a.time)) and float(a.time) >= 0]
                if valid:
                    return min(valid)
            except Exception:
                pass
        # Coarse crustal fallback. It is used only when TauP is unavailable for
        # this ray; all such solutions are flagged as approximate.
        velocity = 6.0 if row["phase"] == "P" else 3.5
        return math.sqrt(distance_km**2 + depth**2) / velocity

    fixed_depth_km = 10.0 if fixed_depth else None
    obs_min = min(row["time"] for row in observations)

    def coarse_seed():
        # PyOcto has already associated picks and estimated a regional source.
        # Reuse its coordinates/origin/depth for BOTH fixed- and free-depth TauP
        # refinements; otherwise the locator needlessly repeats a large national
        # grid search before it can begin the actual inversion.
        if isinstance(initial_guess, dict):
            try:
                guess_lat = float(initial_guess["latitudeSeed"])
                guess_lon = float(initial_guess["longitudeSeed"])
                guess_origin = parse_utc(str(initial_guess["originTimeSeed"])).timestamp()
                guess_depth = fixed_depth_km if fixed_depth else float(initial_guess.get("depthSeed", 30.0))
                guess_depth = min(300.0, max(1.0, float(guess_depth)))
                if (lat_bounds[0] <= guess_lat <= lat_bounds[1]
                        and lon_bounds[0] <= guess_lon <= lon_bounds[1]
                        and math.isfinite(guess_origin) and math.isfinite(guess_depth)):
                    return (0.0, guess_lat, guess_lon, guess_depth, guess_origin)
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        # Search the national/regional source area at useful spatial resolution.
        # The former 17 x 21 grid was spaced several degrees apart and often
        # left the local optimizer starting on the wrong side of the network.
        depth_grid = [fixed_depth_km] if fixed_depth else [5.0, 15.0, 30.0, 50.0, 80.0, 120.0]
        if fixed_depth:
            lat_grid = np.arange(lat_bounds[0], lat_bounds[1] + 0.001, 1.5)
            lon_grid = np.arange(lon_bounds[0], lon_bounds[1] + 0.001, 1.0)
        else:
            # Retain the previously validated free-depth seed grid. P-only
            # solutions benefit from the denser horizontal refinement above;
            # the four-parameter P/S inversion needs its own tested depth grid.
            lat_grid = np.linspace(lat_bounds[0], lat_bounds[1], 17)
            lon_grid = np.linspace(lon_bounds[0], lon_bounds[1], 21)
        best = None
        def inspect_grid(lats, lons, depths, best_row):
            for depth in depths:
                for lat in lats:
                    for lon in lons:
                        times = []
                        for row in observations:
                            dist = _haversine_km(float(lat), float(lon), row["lat"], row["lon"])
                            vel = 6.0 if row["phase"] == "P" else 3.5
                            times.append(math.sqrt(dist*dist + float(depth)**2) / vel)
                        origins = [row["time"] - tt for row, tt in zip(observations, times)]
                        origin0 = float(np.median(origins))
                        residual = np.asarray([row["time"] - (origin0 + tt) for row, tt in zip(observations, times)])
                        score = float(np.sqrt(np.mean(residual**2)))
                        if best_row is None or score < best_row[0]:
                            best_row = (score, float(lat), float(lon), float(depth), origin0)
            return best_row
        best = inspect_grid(lat_grid, lon_grid, depth_grid, best)
        if best is None:
            raise HTTPException(422, "No se pudo generar una aproximación inicial de la fuente.")
        if fixed_depth:
            refine_lats = np.arange(max(lat_bounds[0], best[1] - 2.0), min(lat_bounds[1], best[1] + 2.0) + 0.001, 0.25)
            refine_lons = np.arange(max(lon_bounds[0], best[2] - 2.0), min(lon_bounds[1], best[2] + 2.0) + 0.001, 0.25)
            best = inspect_grid(refine_lats, refine_lons, depth_grid, best)
        return best

    _, seed_lat, seed_lon, seed_depth, seed_origin = coarse_seed()
    origin_offset0 = seed_origin - obs_min
    if fixed_depth:
        lower = np.asarray([lat_bounds[0], lon_bounds[0], -3600.0], dtype=float)
        upper = np.asarray([lat_bounds[1], lon_bounds[1], -0.001], dtype=float)
        x0 = np.asarray([
            min(max(seed_lat, lower[0] + 0.001), upper[0] - 0.001),
            min(max(seed_lon, lower[1] + 0.001), upper[1] - 0.001),
            min(max(origin_offset0, lower[2] + 0.001), upper[2] - 0.001),
        ])
        scales = np.asarray([1.0, 1.0, 30.0])
        def unpack(x):
            return float(x[0]), float(x[1]), float(fixed_depth_km), float(x[2])
    else:
        lower = np.asarray([lat_bounds[0], lon_bounds[0], 0.1, -3600.0], dtype=float)
        upper = np.asarray([lat_bounds[1], lon_bounds[1], 700.0, -0.001], dtype=float)
        x0 = np.asarray([
            min(max(seed_lat, lower[0] + 0.001), upper[0] - 0.001),
            min(max(seed_lon, lower[1] + 0.001), upper[1] - 0.001),
            min(max(seed_depth, lower[2] + 0.1), upper[2] - 0.1),
            min(max(origin_offset0, lower[3] + 0.001), upper[3] - 0.001),
        ])
        scales = np.asarray([1.0, 1.0, 35.0, 30.0])
        def unpack(x):
            return float(x[0]), float(x[1]), float(x[2]), float(x[3])

    def residuals(x):
        lat, lon, depth, origin_offset = unpack(x)
        origin = obs_min + origin_offset
        return np.asarray([
            row["time"] - (origin + travel_seconds(lat, lon, depth, row))
            for row in observations
        ], dtype=float)

    try:
        fit = least_squares(
            residuals, x0, bounds=(lower, upper), loss="soft_l1", f_scale=1.5,
            max_nfev=320, x_scale=scales, diff_step=1e-4,
        )
    except Exception as exc:
        raise HTTPException(422, f"Falló la inversión hipocentral: {str(exc)[:180]}") from exc

    lat, lon, depth, origin_offset = unpack(fit.x)
    origin = obs_min + origin_offset
    resids = residuals(fit.x)
    rms = float(np.sqrt(np.mean(np.square(resids))))

    station_geometry = []
    for (net, sta), (slat, slon, elev_km) in station_positions.items():
        distance_km = _haversine_km(lat, lon, slat, slon)
        try:
            from obspy.geodetics import gps2dist_azimuth
            _, azimuth, _ = gps2dist_azimuth(lat, lon, slat, slon)
        except Exception:
            dlon = math.radians(slon-lon)
            y = math.sin(dlon) * math.cos(math.radians(slat))
            x = math.cos(math.radians(lat))*math.sin(math.radians(slat)) - math.sin(math.radians(lat))*math.cos(math.radians(slat))*math.cos(dlon)
            azimuth = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
        station_geometry.append({
            "network": net, "station": sta,
            "distanceKm": round(distance_km, 1),
            "azimuthDeg": round(float(azimuth) % 360.0, 1),
            "elevationM": round(elev_km*1000.0, 1),
        })

    azimuths = sorted(row["azimuthDeg"] for row in station_geometry)
    circular = azimuths + ([azimuths[0] + 360.0] if azimuths else [])
    gap = max((circular[i+1] - circular[i] for i in range(len(circular)-1)), default=360.0)
    p_count = sum(1 for row in observations if row["phase"] == "P")
    s_count = sum(1 for row in observations if row["phase"] == "S")

    condition_number = None
    try:
        jac = np.asarray(fit.jac, dtype=float)
        singular = np.linalg.svd(jac * scales, compute_uv=False)
        if len(singular) and singular[-1] > 0:
            condition_number = float(singular[0]/singular[-1])
    except Exception:
        pass

    low_confidence = bool(fixed_depth or station_count <= 2 or not fit.success or rms > 2.5 or gap > 270.0
                          or condition_number is None or condition_number >= 1e6)
    if fixed_depth:
        quality = "Solución horizontal preliminar · profundidad fijada a 10 km · baja confianza"
    elif station_count <= 2:
        quality = "Solución preliminar · profundidad estimada con dos estaciones P/S · muy baja confianza"
    elif not fit.success or rms > 5.0 or condition_number is None or condition_number >= 1e9:
        quality = "Solución débil · revisar fases, geometría y residuales"
    elif rms <= 1.0 and gap <= 180.0 and condition_number < 1e6:
        quality = "Solución preliminar con geometría favorable"
    else:
        quality = "Solución preliminar · revisar calidad"

    residual_rows = []
    for row, residual in zip(observations, resids):
        residual_rows.append({
            "network": row["network"], "station": row["station"], "phase": row["phase"],
            "observed": datetime.fromtimestamp(row["time"], timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "residualSeconds": round(float(residual), 3), "source": row["source"],
            "flag": "revisar" if abs(float(residual)) > 2.0 else "ok",
        })

    uncertainty = None
    try:
        dof = max(1, len(resids) - len(fit.x))
        variance = float(np.sum(np.square(resids))/dof)
        if variance > 1e-10 and condition_number is not None and condition_number < 1e6:
            cov = np.linalg.inv(fit.jac.T @ fit.jac)*variance
            lat_sigma = math.sqrt(max(float(cov[0,0]), 0.0))
            lon_sigma = math.sqrt(max(float(cov[1,1]), 0.0))
            origin_sigma = math.sqrt(max(float(cov[-1,-1]), 0.0))
            depth_sigma = 0.0 if fixed_depth else math.sqrt(max(float(cov[2,2]), 0.0))
            horizontal = math.hypot(lat_sigma*111.32, lon_sigma*111.32*math.cos(math.radians(lat)))
            uncertainty = {
                "latitudeDeg": round(lat_sigma, 4), "longitudeDeg": round(lon_sigma, 4),
                "depthKm": round(depth_sigma, 2), "originSeconds": round(origin_sigma, 2),
                "horizontalKm": round(horizontal, 1),
                "note": "La incertidumbre no incluye error del modelo de velocidades ni picking." if not fixed_depth else "Profundidad fijada; no es una incertidumbre de profundidad medida.",
            }
    except Exception:
        uncertainty = None

    return {
        "latitude": round(float(lat), 4), "longitude": round(float(lon), 4),
        "depthKm": round(float(depth), 1), "depthConstrained": fixed_depth,
        "depthConstraintKm": float(fixed_depth_km) if fixed_depth else None,
        "depthConstraintReason": depth_reason,
        "originTime": datetime.fromtimestamp(origin, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "rmsSeconds": round(rms, 3), "azimuthalGapDeg": round(float(gap), 1),
        "quality": quality, "lowConfidence": low_confidence,
        "model": model_name, "travelTimeEngine": "TauP" if taup_available else "velocidad cortical homogénea de respaldo",
        "usedPicks": len(observations), "usedStations": station_count,
        "picksP": p_count, "picksS": s_count,
        "stationGeometry": station_geometry,
        "conditionNumber": round(condition_number, 2) if condition_number is not None and math.isfinite(condition_number) else None,
        "depthAtSearchBoundary": False if fixed_depth else bool(depth <= 0.5 or depth >= 699.5),
        "uncertainty": uncertainty, "residuals": residual_rows,
        "converged": bool(fit.success), "message": str(fit.message),
        "warning": (depth_reason + " " if depth_reason else "") +
                   "La solución es experimental; valida residuales, geometría e incertidumbre. No sustituye una localización oficial.",
    }


@app.post("/api/locate")
def locate(payload: LocateRequest):
    return locate_solution(payload.picks, payload.model)


# -----------------------------------------------------------------------------
# Adquisición automática de red: SeedLink y respaldo FDSN
# -----------------------------------------------------------------------------

SEEDLINK_HOST = os.getenv("SEEDLINK_HOST", "eew.csn.uchile.cl").strip()
SEEDLINK_PORT = int(os.getenv("SEEDLINK_PORT", "18000"))
SEEDLINK_ENABLED = os.getenv("SEEDLINK_ENABLED", "true").strip().lower() not in {"0", "false", "no"}
MONITOR_INDEX_URL = "https://eew.csn.uchile.cl/seedlink/"
AUTO_REGION = {
    "minlatitude": float(os.getenv("AUTO_MIN_LAT", "-60")),
    "maxlatitude": float(os.getenv("AUTO_MAX_LAT", "-15")),
    "minlongitude": float(os.getenv("AUTO_MIN_LON", "-115")),
    "maxlongitude": float(os.getenv("AUTO_MAX_LON", "-65")),
}
MAX_SEEDLINK_STATIONS = int(os.getenv("MAX_SEEDLINK_STATIONS", "32"))
MAX_EVENT_STATIONS = int(os.getenv("MAX_EVENT_STATIONS", "32"))
MAX_FDSN_FALLBACK_STATIONS = int(os.getenv("MAX_FDSN_FALLBACK_STATIONS", "24"))
FDSN_GET_FALLBACK_STATIONS_PER_BATCH = max(2, min(8, int(os.getenv("FDSN_GET_FALLBACK_STATIONS_PER_BATCH", "3"))))
FDSN_POLL_INTERVAL = int(os.getenv("FDSN_POLL_INTERVAL", "60"))
FDSN_WINDOW_SECONDS = int(os.getenv("FDSN_WINDOW_SECONDS", "180"))
FDSN_DATA_DELAY_SECONDS = int(os.getenv("FDSN_DATA_DELAY_SECONDS", "60"))
FDSN_MAX_ADAPTIVE_DELAY_SECONDS = max(60, int(os.getenv("FDSN_MAX_ADAPTIVE_DELAY_SECONDS", "300")))
FDSN_ADAPTIVE_DELAY_STEP_SECONDS = max(15, int(os.getenv("FDSN_ADAPTIVE_DELAY_STEP_SECONDS", "30")))

DEFAULT_MONITOR_SETTINGS: dict[str, Any] = {
    "region": {"minlatitude": -60.0, "maxlatitude": -15.0, "minlongitude": -115.0, "maxlongitude": -65.0},
    "seedlinkEnabled": SEEDLINK_ENABLED,
    "maxSeedLinkStations": min(MAX_SEEDLINK_STATIONS, 32),
    "maxFdsnStations": min(MAX_FDSN_FALLBACK_STATIONS, 24),
    "fdsnPollIntervalSeconds": FDSN_POLL_INTERVAL,
    "fdsnWindowSeconds": max(180, FDSN_WINDOW_SECONDS),
    "fdsnDelaySeconds": max(60, FDSN_DATA_DELAY_SECONDS),
    "filterLowHz": 0.5,
    "filterHighHz": 10.0,
    "staSeconds": 0.5,
    "ltaSeconds": 8.0,
    "triggerOn": 2.2,
    "triggerOff": 1.15,
    "minimumCandidateRatio": 2.2,
    "associationWindowSeconds": 900,
    "maximumRmsSeconds": 2.5,
    "maximumAzimuthalGapDegrees": 270.0,
    "magnitudeSwitchThreshold": 4.5,
    "excludedStations": [],
}


def normalize_monitor_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate user-editable monitor preferences before they reach the worker."""
    raw = raw or {}
    result = json.loads(json.dumps(DEFAULT_MONITOR_SETTINGS))
    region = raw.get("region") if isinstance(raw.get("region"), dict) else {}
    for key in ("minlatitude", "maxlatitude", "minlongitude", "maxlongitude"):
        if key in region:
            try:
                result["region"][key] = float(region[key])
            except (TypeError, ValueError):
                raise ValueError(f"Límite geográfico no válido: {key}")
    r = result["region"]
    if not (-90 <= r["minlatitude"] < r["maxlatitude"] <= 90 and -180 <= r["minlongitude"] < r["maxlongitude"] <= 180):
        raise ValueError("Los límites geográficos no forman una región válida.")

    integer_ranges = {
        "maxSeedLinkStations": (2, 32), "maxFdsnStations": (2, 24),
        "fdsnPollIntervalSeconds": (30, 180), "fdsnWindowSeconds": (30, 300),
        "fdsnDelaySeconds": (5, 300), "associationWindowSeconds": (120, 1500),
    }
    float_ranges = {
        "filterLowHz": (0.05, 5.0), "filterHighHz": (1.0, 20.0),
        "staSeconds": (0.2, 2.0), "ltaSeconds": (4.0, 30.0),
        "triggerOn": (1.8, 10.0), "triggerOff": (1.0, 4.0),
        "minimumCandidateRatio": (1.8, 10.0), "maximumRmsSeconds": (0.8, 4.0),
        "maximumAzimuthalGapDegrees": (120.0, 300.0), "magnitudeSwitchThreshold": (3.5, 6.5),
    }
    for key, (low, high) in integer_ranges.items():
        if key in raw:
            try:
                value = int(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"El parámetro {key} debe ser entero.")
            if not low <= value <= high:
                raise ValueError(f"{key} debe estar entre {low} y {high}.")
            result[key] = max(30, value) if key == "fdsnDelaySeconds" else value
    for key, (low, high) in float_ranges.items():
        if key in raw:
            try:
                value = float(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"El parámetro {key} debe ser numérico.")
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{key} debe estar entre {low} y {high}.")
            result[key] = value
    if result["filterHighHz"] <= result["filterLowHz"]:
        raise ValueError("La frecuencia superior debe ser mayor que la inferior.")
    if result["ltaSeconds"] <= result["staSeconds"]:
        raise ValueError("La ventana LTA debe ser mayor que STA.")
    if result["triggerOff"] >= result["triggerOn"]:
        raise ValueError("El umbral de apagado debe ser menor que el umbral de disparo.")
    result["seedlinkEnabled"] = bool(raw.get("seedlinkEnabled", result["seedlinkEnabled"]))
    excluded = raw.get("excludedStations", result["excludedStations"])
    if not isinstance(excluded, list):
        raise ValueError("La lista de estaciones excluidas no es válida.")
    result["excludedStations"] = sorted({str(item).strip().upper() for item in excluded if str(item).strip() and len(str(item)) <= 20})[:500]
    return result


class _SeedLinkMonitorHTMLParser(HTMLParser):
    """Read station codes and latency from absolute or relative CSN monitor links."""
    def __init__(self):
        super().__init__()
        self.rows: list[tuple[str, str, str]] = []
        self._in_row = False
        self._in_cell = False
        self._in_link = False
        self._row_text: list[str] = []
        self._cells: list[str] = []
        self._cell_text: list[str] = []
        self._href_station: tuple[str, str] | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        tag = tag.lower()
        if tag == "tr":
            self._in_row = True
            self._in_cell = False
            self._in_link = False
            self._row_text = []
            self._cells = []
            self._cell_text = []
            self._href_station = None
            self._link_text = []
        elif self._in_row and tag in {"td", "th"}:
            self._in_cell = True
            self._cell_text = []
        elif self._in_row and tag == "a":
            self._in_link = True
            href = attrs.get("href", "")
            match = re.search(r"(?:^|/)([A-Za-z0-9]+)_([A-Za-z0-9]+)\.html(?:$|[?#])", href)
            if match:
                self._href_station = (match.group(1).upper(), match.group(2).upper())
            self._link_text = []

    def handle_data(self, data):
        if self._in_row:
            clean = data.strip()
            if clean:
                self._row_text.append(clean)
                if self._in_cell:
                    self._cell_text.append(clean)
                if self._in_link:
                    self._link_text.append(clean)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "a" and self._in_row:
            self._in_link = False
        elif tag in {"td", "th"} and self._in_row and self._in_cell:
            self._cells.append(" ".join(self._cell_text).strip())
            self._in_cell = False
            self._cell_text = []
        elif tag == "tr" and self._in_row:
            if self._href_station:
                network, station = self._href_station
            else:
                network = self._cells[0].strip().upper() if self._cells else ""
                station = "".join(self._link_text).strip().upper()
            if network and station:
                text = " ".join(self._row_text)
                durations = re.findall(r"(\d+(?:\.\d+)?)\s*(s|m|h|d)\b", text, flags=re.I)
                latency = ""
                if durations:
                    value, unit = durations[0]
                    scale = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit.lower()]
                    latency = str(float(value) * scale)
                self.rows.append((network, station, latency))
            self._in_row = False
            self._in_cell = False
            self._in_link = False
            self._row_text = []
            self._cells = []
            self._cell_text = []
            self._href_station = None
            self._link_text = []


def _seedlink_selectors(station: dict[str, Any]) -> list[str]:
    """Return valid exact SeedLink channel selectors for one station.

    The inventory's ``MIX`` value is an internal indication that vertical and
    horizontal components use different bands; it is not a legal SeedLink
    selector. Subscribe to the actual three-character channel codes instead.
    """
    codes: list[str] = []
    for channel in station.get("channels", []):
        code = str(channel.get("channel", "")).strip().upper()
        if len(code) == 3 and code not in codes:
            codes.append(code)
    if codes:
        return codes
    fallback = str(station.get("selector", "")).strip().upper()
    return [fallback] if len(fallback) == 3 and fallback != "MIX" else []


def _even_station_sample(stations: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Select a geographically distributed subset, preferring recently active stations."""
    if limit <= 0 or not stations:
        return []
    if len(stations) <= limit:
        return list(stations)
    rows = list(stations)
    # Project lon to an approximate local distance scale for Chile; this is used
    # only for sampling network geometry, not for scientific event calculations.
    def xy(row):
        lat = float(row["latitude"])
        lon = float(row["longitude"])
        return (lat * 111.32, lon * 111.32 * math.cos(math.radians(lat)))

    coords = {id(row): xy(row) for row in rows}
    active = [r for r in rows if r.get("status") == "activo" and r.get("latencySeconds") is not None]
    inactive = [r for r in rows if r not in active]
    # Start from the lowest-latency live station. If the live pool is large,
    # keep the remaining selections inside that pool; never dilute a limited
    # station budget with silent inventory while known-live stations are available.
    if active:
        first = min(active, key=lambda r: float(r.get("latencySeconds") or 9999))
    else:
        mean_x = sum(coords[id(r)][0] for r in rows) / len(rows)
        mean_y = sum(coords[id(r)][1] for r in rows) / len(rows)
        first = min(rows, key=lambda r: (coords[id(r)][0]-mean_x)**2 + (coords[id(r)][1]-mean_y)**2)
    selected = [first]
    active_remaining = [r for r in active if r is not first]
    inactive_remaining = [r for r in inactive if r is not first]
    while len(selected) < limit and (active_remaining or inactive_remaining):
        # Exhaust live stations first; then use the rest of the inventory to
        # expand geographical coverage when the live count is below the limit.
        candidates = active_remaining if active_remaining else inactive_remaining
        chosen = max(candidates, key=lambda row: min(
            (coords[id(row)][0] - coords[id(sel)][0])**2 + (coords[id(row)][1] - coords[id(sel)][1])**2
            for sel in selected
        ))
        selected.append(chosen)
        candidates.remove(chosen)
    return selected


_DISCOVERY_CACHE_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[str, Any] = {"expires": 0.0, "stations": None, "meta": None}
DISCOVERY_CACHE_SECONDS = int(os.getenv("DISCOVERY_CACHE_SECONDS", "900"))


def _parse_station_text_inventory(text: str) -> dict[tuple[str, str], dict[str, Any]]:
    """Parse the compact FDSN Station text format (channel level)."""
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    family_rank = {"HH": 0, "BH": 1, "HN": 2, "EH": 3, "LH": 4}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cols = [part.strip() for part in line.split("|")]
        if len(cols) < 15:
            continue
        try:
            net, sta, loc, cha = cols[0], cols[1], cols[2], cols[3]
            lat, lon, elev = float(cols[4]), float(cols[5]), float(cols[6] or 0)
            sample_rate = float(cols[14]) if cols[14] else None
        except (ValueError, IndexError):
            continue
        if not net or not sta or not cha or not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        family = cha[:2].upper()
        component = cha[-1:].upper()
        if family not in family_rank or component not in {"Z", "N", "E", "1", "2"}:
            continue
        key = (net, sta)
        item = grouped.setdefault(key, {
            "network": net, "station": sta, "latitude": lat, "longitude": lon,
            "elevation": elev, "_groups": {},
        })
        if abs(item["latitude"] - lat) > 0.02 or abs(item["longitude"] - lon) > 0.02:
            # Prefer first active coordinate tuple; avoid mixing channel epochs.
            continue
        item["_groups"].setdefault(family, []).append({
            "channel": cha, "location": "" if loc == "--" else loc,
            "sampleRate": sample_rate if sample_rate and math.isfinite(sample_rate) else None,
        })

    result: dict[tuple[str, str], dict[str, Any]] = {}
    for key, item in grouped.items():
        groups = item.pop("_groups")
        for family in sorted(groups, key=lambda f: family_rank[f]):
            channels = groups[family]
            # Choose one location code and retain every available orthogonal
            # component. The vertical drives P picking; both horizontals improve
            # S picking, Wood-Anderson amplitudes and spectral magnitude coverage.
            by_location: dict[str, list[dict[str, Any]]] = {}
            for ch in channels:
                by_location.setdefault(ch["location"], []).append(ch)
            location_sets = sorted(by_location.items(), key=lambda pair: (pair[0] != "", pair[0]))
            selected = None
            for location, rows in location_sets:
                by_component = {r["channel"][-1:].upper(): r for r in rows}
                vertical = by_component.get("Z")
                horizontals = [by_component[c] for c in ("N", "E", "1", "2") if c in by_component]
                if vertical and horizontals:
                    selected = [vertical, *horizontals]
                    break
            if selected:
                item.update({
                    "channels": selected,
                    "selector": family + "?",
                    "status": "desconocido",
                    "latencySeconds": None,
                })
                result[key] = item
                break

        # Some stations expose the vertical and horizontal components under
        # different band codes (for example HHZ with BHN/BHE). If no complete
        # same-family triplet exists, build one by location across families,
        # preferring HH, then BH, HN, EH and LH while retaining all horizontals.
        if key not in result:
            mixed_rows = [row for family_rows in groups.values() for row in family_rows]
            mixed_by_location: dict[str, list[dict[str, Any]]] = {}
            for row in mixed_rows:
                mixed_by_location.setdefault(row["location"], []).append(row)
            for location, rows in sorted(mixed_by_location.items(), key=lambda pair: (pair[0] != "", pair[0])):
                best_by_component: dict[str, dict[str, Any]] = {}
                for row in sorted(rows, key=lambda item: (
                    family_rank.get(item["channel"][:2].upper(), 99),
                    -(float(item.get("sampleRate") or 0.0)),
                )):
                    component = row["channel"][-1:].upper()
                    best_by_component.setdefault(component, row)
                vertical = best_by_component.get("Z")
                horizontals = [best_by_component[c] for c in ("N", "E", "1", "2") if c in best_by_component]
                if vertical and horizontals:
                    item.update({
                        "channels": [vertical, *horizontals],
                        "selector": "MIX",
                        "status": "desconocido",
                        "latencySeconds": None,
                    })
                    result[key] = item
                    break
    return result


def _stationxml_to_inventory(content: bytes) -> dict[tuple[str, str], dict[str, Any]]:
    root = ET.fromstring(content)
    rows = []
    for net_el in root.iter():
        if local_name(net_el.tag) != "Network":
            continue
        net_code = net_el.attrib.get("code", "")
        for sta_el in list(net_el):
            if local_name(sta_el.tag) != "Station":
                continue
            sta_code = sta_el.attrib.get("code", "")
            lat = child_text(sta_el, "Latitude", "nan")
            lon = child_text(sta_el, "Longitude", "nan")
            elev = child_text(sta_el, "Elevation", "0")
            for ch_el in list(sta_el):
                if local_name(ch_el.tag) != "Channel":
                    continue
                cha = ch_el.attrib.get("code", "")
                loc = ch_el.attrib.get("locationCode", "") or "--"
                rows.append("|".join([
                    net_code, sta_code, loc, cha, lat, lon, elev, "0", "0", "0",
                    "", "", "", "", child_text(ch_el, "SampleRate", ""), "", "",
                ]))
    return _parse_station_text_inventory("\n".join(rows))


def _fetch_fdsn_station_text(region: dict[str, float] | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    region = region or AUTO_REGION
    params = {
        "format": "text", "level": "channel", "network": "*",
        "channel": "HH?,BH?,HN?,EH?,LH?",
        "minlatitude": region["minlatitude"], "maxlatitude": region["maxlatitude"],
        "minlongitude": region["minlongitude"], "maxlongitude": region["maxlongitude"],
        "includerestricted": "false",
    }
    response = requests.get(STATION_URL, params=params, timeout=(4, 24),
                            headers={"User-Agent": "SismoAnalisisChile/monitor"})
    if response.status_code >= 400:
        raise RuntimeError(f"FDSN Station HTTP {response.status_code}: {response.text[:160]}")
    text = response.text or ""
    is_xml = text.lstrip().startswith("<?xml") or "<FDSNStationXML" in text[:500]
    inventory = _stationxml_to_inventory(response.content) if is_xml and response.content else _parse_station_text_inventory(text)
    if not inventory:
        # Compatibility fallback for endpoints that ignore format=text or return
        # a non-standard text header. Avoid a second request when XML was received.
        if not is_xml:
            xml_params = dict(params)
            xml_params["format"] = "xml"
            response = requests.get(STATION_URL, params=xml_params, timeout=(4, 24),
                                    headers={"User-Agent": "SismoAnalisisChile/monitor"})
            response.raise_for_status()
            inventory = _stationxml_to_inventory(response.content)
    if not inventory:
        raise RuntimeError("El inventario FDSN no devolvió estaciones con pares vertical-horizontal compatibles.")
    return inventory


def _fetch_seedlink_status_rows() -> tuple[list[tuple[str, str, str]], bool]:
    try:
        page = requests.get(MONITOR_INDEX_URL, timeout=(3, 7),
                            headers={"User-Agent": "SismoAnalisisChile/monitor"})
        if page.status_code != 200 or not page.text:
            return [], False
        parser = _SeedLinkMonitorHTMLParser()
        parser.feed(page.text)
        return parser.rows, bool(parser.rows)
    except requests.RequestException:
        return [], False


def discover_live_stations(progress=None, region: dict[str, float] | None = None,
                           station_limit: int | None = None,
                           excluded_stations: list[str] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Discover available CSN channels, merge recent SeedLink monitor status and cache by region."""
    region = region or AUTO_REGION
    station_limit = max(2, min(64, int(station_limit or MAX_SEEDLINK_STATIONS)))
    excluded = {str(x).upper() for x in (excluded_stations or [])}
    cache_key = ":".join(f"{region[k]:.2f}" for k in ("minlatitude", "maxlatitude", "minlongitude", "maxlongitude"))
    now = time.time()
    cached_rows = None
    cached_meta = None
    with _DISCOVERY_CACHE_LOCK:
        cached = _DISCOVERY_CACHE.get(cache_key)
        if cached and now < float(cached.get("expires", 0)):
            cached_rows = json.loads(json.dumps(cached["stations"]))
            cached_meta = json.loads(json.dumps(cached["meta"]))
            cached_meta["discoveryCached"] = True
    if cached_rows is None:
        if progress:
            progress("Consultando inventario compacto y latencias recientes del CSN…")
        with ThreadPoolExecutor(max_workers=2) as pool:
            station_future = pool.submit(_fetch_fdsn_station_text, region)
            status_future = pool.submit(_fetch_seedlink_status_rows)
            try:
                inventory = station_future.result(timeout=28)
            except Exception as exc:
                raise RuntimeError(f"No se pudo obtener el inventario FDSN: {str(exc)[:190]}") from exc
            try:
                live_rows, status_page_ok = status_future.result(timeout=9)
            except Exception:
                live_rows, status_page_ok = [], False
        active: dict[tuple[str, str], float] = {}
        for net_code, sta_code, latency_raw in live_rows:
            try:
                latency = float(latency_raw)
            except (ValueError, TypeError):
                continue
            if 0 <= latency <= 180:
                active[(net_code, sta_code)] = latency
        # Do not discard stations absent from the HTML status page: the page is
        # a telemetry hint, not the authoritative station inventory. Retaining
        # every channel-compatible station lets the geographic sampler fill
        # network gaps and makes station management truthful (active, unknown,
        # and currently silent are distinct states).
        matched = set(inventory).intersection(active)
        chosen = list(inventory.values())
        status_page_ok = len(matched) >= 2
        for row in chosen:
            latency = active.get((row["network"], row["station"]))
            row["latencySeconds"] = latency
            row["status"] = "activo" if latency is not None else "sin verificar"
        chosen.sort(key=lambda row: (float(row["latitude"]), float(row["longitude"])))
        cached_rows = chosen
        cached_meta = {
            "inventoryStations": len(inventory),
            "activeStationsInMonitor": len(active),
            "seedlinkMonitorVerified": status_page_ok,
            "discoveryCached": False,
            "region": region,
        }
        with _DISCOVERY_CACHE_LOCK:
            _DISCOVERY_CACHE[cache_key] = {
                "stations": json.loads(json.dumps(cached_rows)),
                "meta": json.loads(json.dumps(cached_meta)),
                "expires": time.time() + DISCOVERY_CACHE_SECONDS,
            }
    filtered = [row for row in cached_rows if f"{row['network']}.{row['station']}".upper() not in excluded]
    stream_stations = _even_station_sample(filtered, station_limit)
    meta = dict(cached_meta or {})
    meta.update({
        "stationsSelected": len(stream_stations),
        "stationsExcluded": len(cached_rows) - len(filtered),
        "region": region,
    })
    if progress:
        progress(f"Red preparada: {len(stream_stations)} estaciones seleccionadas de {len(filtered)} disponibles.")
    return stream_stations, meta


@app.get("/api/diagnostics/acquisition")
def acquisition_diagnostics():
    """Run a real, bounded CSN waveform acquisition test from the deployed server.

    This endpoint is intentionally separate from Render's lightweight readiness
    check. It checks the public station/SeedLink status pages, FDSN availability,
    and an actual MiniSEED DataSelect download.
    """
    now = datetime.now(timezone.utc)
    result: dict[str, Any] = {
        "ok": False, "checkedAtUTC": iso_utc(now),
        "services": {}, "network": {}, "availability": {},
        "dataSelect": {"ok": False, "traceCount": 0, "sampleCount": 0, "traces": [], "errors": []},
        "seedlink": {"ok": False, "host": SEEDLINK_HOST, "port": SEEDLINK_PORT,
                     "note": "La prueba TCP no acredita que se reciban paquetes SeedLink."},
    }
    # The station and SeedLink monitor endpoints are independent evidence.
    for key, url in (("station", f"{CSN_BASE}/station/1/version"),
                     ("dataselect", f"{CSN_BASE}/dataselect/1/version"),
                     ("availability", f"{CSN_BASE}/availability/1/version")):
        try:
            response = requests.get(url, timeout=(3, 8), headers={"User-Agent": "SismoAnalisisChile/diagnostic"})
            result["services"][key] = {
                "ok": response.status_code == 200, "httpStatus": response.status_code,
                "version": response.text.strip()[:80] if response.status_code == 200 else None,
                "error": None if response.status_code == 200 else f"HTTP {response.status_code}: {(response.text or '')[:120]}",
            }
        except requests.RequestException as exc:
            result["services"][key] = {"ok": False, "httpStatus": None, "version": None, "error": str(exc)[:180]}
    try:
        with socket.create_connection((SEEDLINK_HOST, SEEDLINK_PORT), timeout=2.5):
            result["seedlink"].update({"ok": True, "message": "Puerto TCP accesible; falta confirmar recepción de trazas."})
    except OSError as exc:
        result["seedlink"]["error"] = str(exc)[:180]

    try:
        stations, meta = discover_live_stations(region=AUTO_REGION, station_limit=6)
        result["network"] = {
            "ok": len(stations) >= 2, "inventoryCandidates": int(meta.get("inventoryStations", len(stations))),
            "activeInMonitor": int(meta.get("activeStationsInMonitor", 0)),
            "selected": [{"id": f"{row['network']}.{row['station']}",
                          "status": row.get("status"), "latencySeconds": row.get("latencySeconds"),
                          "channels": [c.get("channel") for c in row.get("channels", [])]}
                         for row in stations],
            "error": None if len(stations) >= 2 else "El inventario no entregó al menos dos estaciones compatibles.",
        }
    except Exception as exc:
        result["network"] = {"ok": False, "error": f"Descubrimiento: {exc.__class__.__name__}: {str(exc)[:180]}"}
        return result

    # Query the last 30 minutes in Availability first. This tells us whether the
    # archive has records at all, independently of the DataSelect download.
    availability_start = (now - timedelta(minutes=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    availability_end = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    result["availability"] = _query_fdsn_availability(stations, availability_start, availability_end, timeout=(4, 14))

    # If the archive reports a recent end time, probe that exact available edge.
    # Otherwise test a conservative 3–5 minute delayed window, never old records.
    latest_text = result["availability"].get("latestEndUTC")
    latest_epoch = None
    if latest_text:
        try:
            latest_epoch = parse_utc(latest_text).timestamp()
        except Exception:
            latest_epoch = None
    now_epoch = now.timestamp()
    if latest_epoch is not None and 0 <= now_epoch - latest_epoch <= 900:
        probe_end_epoch = min(latest_epoch, now_epoch - 30)
    else:
        probe_end_epoch = now_epoch - 180
    probe_start_epoch = probe_end_epoch - 120
    start_iso = datetime.fromtimestamp(probe_start_epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    end_iso = datetime.fromtimestamp(probe_end_epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    batches = _build_fdsn_bulk_batches(stations, start_iso, end_iso, stations_per_batch=6)
    payloads: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for batch in batches:
        try:
            response = requests.post(
                DATASELECT_URL, data=batch["body"],
                headers={"Content-Type": "text/plain", "User-Agent": "SismoAnalisisChile/diagnostic"},
                timeout=(4, 20),
            )
            if response.status_code == 204 or not response.content:
                fallback, fallback_errors = _fetch_fdsn_get_fallback(
                    batch.get("stationSelections", []), start_iso, end_iso, timeout=(4, 14)
                )
                payloads.extend(fallback)
                errors.extend(fallback_errors)
            elif response.status_code >= 400:
                errors.append({"station": ",".join(batch.get("stationIds", [])),
                               "message": f"POST DataSelect HTTP {response.status_code}: {(response.text or '')[:140]}"})
                fallback, fallback_errors = _fetch_fdsn_get_fallback(
                    batch.get("stationSelections", []), start_iso, end_iso, timeout=(4, 14)
                )
                payloads.extend(fallback)
                errors.extend(fallback_errors)
            else:
                payloads.append({"raw": response.content, "httpStatus": response.status_code,
                                 "station": ",".join(batch.get("stationIds", [])), "source": "POST por lotes"})
        except requests.RequestException as exc:
            errors.append({"station": ",".join(batch.get("stationIds", [])), "message": f"POST DataSelect: {str(exc)[:140]}"})
            fallback, fallback_errors = _fetch_fdsn_get_fallback(
                batch.get("stationSelections", []), start_iso, end_iso, timeout=(4, 14)
            )
            payloads.extend(fallback)
            errors.extend(fallback_errors)

    try:
        from obspy import read
        traces: list[dict[str, Any]] = []
        sample_count = 0
        parse_errors: list[str] = []
        for item in payloads:
            try:
                stream = read(io.BytesIO(item["raw"]), format="MSEED")
                for trace in stream:
                    npts = int(getattr(trace.stats, "npts", len(getattr(trace, "data", []))))
                    if npts <= 0:
                        continue
                    sample_count += npts
                    traces.append({
                        "id": f"{trace.stats.network}.{trace.stats.station}.{trace.stats.location or '--'}.{trace.stats.channel}",
                        "samples": npts, "sampleRateHz": float(trace.stats.sampling_rate),
                        "startUTC": iso_utc(trace.stats.starttime), "endUTC": iso_utc(trace.stats.endtime),
                        "source": item.get("source", ""),
                    })
            except Exception as exc:
                parse_errors.append(f"{item.get('source', 'MiniSEED')}: {str(exc)[:140]}")
        result["dataSelect"] = {
            "ok": bool(traces), "httpPayloads": len(payloads),
            "traceCount": len(traces), "sampleCount": sample_count,
            "window": {"start": start_iso, "end": end_iso},
            "traces": traces[:20], "errors": (errors + [{"station": "MiniSEED", "message": m} for m in parse_errors])[:20],
            "message": ("Se recibieron muestras MiniSEED reales." if traces else
                        "DataSelect no entregó MiniSEED interpretable en la ventana probada."),
        }
    except Exception as exc:
        result["dataSelect"] = {
            "ok": False, "traceCount": 0, "sampleCount": 0, "traces": [],
            "errors": (errors + [{"station": "ObsPy", "message": str(exc)[:180]}])[:20],
        }
    result["ok"] = bool(result["dataSelect"].get("ok"))
    return result


def _station_separation_km(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Great-circle separation for the conservative P-arrival moveout screen."""
    lat1, lon1 = math.radians(float(a["latitude"])), math.radians(float(a["longitude"]))
    lat2, lon2 = math.radians(float(b["latitude"])), math.radians(float(b["longitude"]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    return 6371.0088 * 2.0 * math.asin(min(1.0, math.sqrt(max(0.0, h))))


def _p_arrivals_pair_compatible(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Reject P-pick pairs whose differential time exceeds plausible crustal moveout.

    This is an intentionally permissive association screen, not a location
    calculation: a 3.0 km/s minimum apparent velocity plus 10 s tolerance allows
    path and picking uncertainty while rejecting unrelated close-station noise.
    """
    separation = _station_separation_km(a, b)
    dt = abs(parse_utc(a["time"]).timestamp() - parse_utc(b["time"]).timestamp())
    return dt <= (separation / 3.0) + 10.0


def _associate_p_arrivals_grid(
    picks: list[dict[str, Any]],
    min_stations: int = 6,
    minimum_ratio: float = 2.2,
    origin_window_seconds: float = 8.0,
) -> dict[str, Any] | None:
    """Find a physically coherent P-wave cluster using source-grid origin times.

    Pairwise station distance alone is not enough for a national network: a wide
    time window can make unrelated triggers from northern and southern Chile
    appear mutually compatible. This routine tests candidate source locations
    and average crustal P velocities, then keeps only picks whose inferred origin
    times form one compact cluster. It is an association/seed estimator, not a
    final hypocentral inversion.
    """
    try:
        min_stations = max(3, int(min_stations))
        minimum_ratio = float(minimum_ratio)
        origin_window_seconds = float(origin_window_seconds)
        valid = []
        newest = max((parse_utc(row["time"]).timestamp() for row in picks if row.get("phase") == "P"), default=None)
        if newest is None:
            return None
        # Keep a small history per station so repeated triggers do not multiply
        # the station count, while still allowing a later event to supersede one.
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in picks:
            if row.get("phase") != "P":
                continue
            ratio = float(row.get("candidateRatio", row.get("score", 0)) or 0)
            if not math.isfinite(ratio) or ratio < minimum_ratio:
                continue
            lat, lon = float(row.get("latitude", math.nan)), float(row.get("longitude", math.nan))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            epoch = parse_utc(row["time"]).timestamp()
            if newest - epoch > 1500:
                continue
            key = (str(row.get("network", "")), str(row.get("station", "")))
            if not all(key):
                continue
            grouped.setdefault(key, []).append({**row, "_epoch": epoch, "_ratio": ratio})
        for rows in grouped.values():
            # Exactly one current P pick per station prevents duplicate triggers
            # from inflating the network support count.
            valid.append(max(rows, key=lambda r: (r["_epoch"], r["_ratio"])))
        eligible_station_count = len(grouped)
        if eligible_station_count < min_stations:
            return None
        # A wide network can produce many unrelated STA/LTA triggers. Requiring
        # only six matches out of dozens leaves a non-trivial chance coincidence.
        # The common-origin hypothesis must explain at least 30% of eligible
        # station candidates, while still respecting the configured absolute floor.
        required_support = max(min_stations, int(math.ceil(eligible_station_count * 0.30)))

        station_rows: dict[tuple[str, str], dict[str, Any]] = {}
        for row in valid:
            key = (row["network"], row["station"])
            station_rows[key] = row
        # A source must be constrained by an actual spatially distributed
        # network, not several stations at effectively the same site.
        station_coords = [(r["latitude"], r["longitude"]) for r in station_rows.values()]
        max_separation = 0.0
        for i, (lat1, lon1) in enumerate(station_coords):
            for lat2, lon2 in station_coords[i + 1:]:
                max_separation = max(max_separation, _haversine_km(lat1, lon1, lat2, lon2))
        if max_separation < 40.0:
            return None

        station_lats = np.asarray([r["latitude"] for r in valid], dtype=float)
        station_lons = np.asarray([r["longitude"] for r in valid], dtype=float)
        observed = np.asarray([r["_epoch"] for r in valid], dtype=float)
        network_min_lat, network_max_lat = float(np.min(station_lats)), float(np.max(station_lats))
        network_min_lon, network_max_lon = float(np.min(station_lons)), float(np.max(station_lons))
        lat_bounds = (max(-70.0, network_min_lat - 5.0), min(-5.0, network_max_lat + 5.0))
        lon_bounds = (max(-105.0, network_min_lon - 10.0), min(-60.0, network_max_lon + 4.0))
        if lat_bounds[0] >= lat_bounds[1] or lon_bounds[0] >= lon_bounds[1]:
            return None

        def evaluate(latitudes: np.ndarray, longitudes: np.ndarray, velocities: list[float], best: dict[str, Any] | None):
            for source_lat in latitudes:
                phi1 = math.radians(float(source_lat))
                phi2 = np.radians(station_lats)
                dphi = phi2 - phi1
                for source_lon in longitudes:
                    dlambda = np.radians(station_lons - float(source_lon))
                    h = np.sin(dphi / 2.0) ** 2 + math.cos(phi1) * np.cos(phi2) * np.sin(dlambda / 2.0) ** 2
                    distances = 2.0 * 6371.0088 * np.arcsin(np.sqrt(np.clip(h, 0.0, 1.0)))
                    slant = np.sqrt(distances * distances + 10.0 * 10.0)
                    for velocity in velocities:
                        origin_estimates = observed - slant / float(velocity)
                        order = np.argsort(origin_estimates)
                        ordered = origin_estimates[order]
                        left = 0
                        for right in range(len(ordered)):
                            while ordered[right] - ordered[left] > origin_window_seconds:
                                left += 1
                            count = right - left + 1
                            if count < required_support:
                                continue
                            chosen_indices = order[left:right + 1]
                            chosen_origins = origin_estimates[chosen_indices]
                            origin = float(np.median(chosen_origins))
                            residuals = chosen_origins - origin
                            rms = float(np.sqrt(np.mean(residuals * residuals)))
                            mad = float(np.median(np.abs(residuals)))
                            # Prioritise unique station support, then a compact
                            # origin-time cluster. The station list is deduped
                            # before final publication below.
                            score = count * 100.0 - rms * 2.0 - mad
                            if best is None or score > best["score"]:
                                best = {
                                    "score": score, "latitude": float(source_lat),
                                    "longitude": float(source_lon), "velocity": float(velocity),
                                    "origin": origin, "rms": rms, "mad": mad,
                                    "indices": chosen_indices.copy(),
                                }
            return best

        coarse_lats = np.arange(lat_bounds[0], lat_bounds[1] + 0.001, 1.0)
        coarse_lons = np.arange(lon_bounds[0], lon_bounds[1] + 0.001, 1.0)
        best = evaluate(coarse_lats, coarse_lons, [5.5, 6.0, 6.5, 7.0, 7.5], None)
        if best is None:
            return None
        refine_lats = np.arange(max(lat_bounds[0], best["latitude"] - 1.0), min(lat_bounds[1], best["latitude"] + 1.0) + 0.001, 0.25)
        refine_lons = np.arange(max(lon_bounds[0], best["longitude"] - 1.0), min(lon_bounds[1], best["longitude"] + 1.0) + 0.001, 0.25)
        refine_velocities = sorted({round(max(5.0, min(8.0, best["velocity"] + offset)), 2) for offset in (-0.5, -0.25, 0.0, 0.25, 0.5)})
        best = evaluate(refine_lats, refine_lons, refine_velocities, best)
        if best is None or best["rms"] > 3.5 or best["mad"] > 2.5:
            return None

        # Keep no more than one arrival per station, choosing the candidate
        # closest to the common origin estimate (ratio breaks exact ties).
        chosen = []
        for index in best["indices"]:
            row = valid[int(index)]
            predicted_travel = math.sqrt(_haversine_km(best["latitude"], best["longitude"], row["latitude"], row["longitude"]) ** 2 + 100.0) / best["velocity"]
            residual = row["_epoch"] - (best["origin"] + predicted_travel)
            chosen.append((abs(residual), -row["_ratio"], row, residual))
        chosen.sort(key=lambda item: (item[0], item[1]))
        unique: dict[tuple[str, str], tuple[float, float, dict[str, Any], float]] = {}
        for item in chosen:
            key = (item[2]["network"], item[2]["station"])
            unique.setdefault(key, item)
        selected = [item[2] for item in unique.values()]
        residual_values = [float(item[3]) for item in unique.values()]
        if len(selected) < required_support:
            return None
        final_rms = float(np.sqrt(np.mean(np.square(residual_values))))
        if final_rms > 3.5:
            return None
        clean = []
        for row in selected:
            clean.append({key: value for key, value in row.items() if not key.startswith("_")})
        origin_epoch = float(np.median([parse_utc(row["time"]).timestamp() -
            math.sqrt(_haversine_km(best["latitude"], best["longitude"], row["latitude"], row["longitude"]) ** 2 + 100.0) / best["velocity"]
            for row in clean]))
        return {
            "picks": clean,
            "latitudeSeed": round(best["latitude"], 3),
            "longitudeSeed": round(best["longitude"], 3),
            "originTimeSeed": datetime.fromtimestamp(origin_epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "velocityKmS": round(best["velocity"], 2),
            "originSpreadRmsSeconds": round(final_rms, 3),
            "originSpreadMadSeconds": round(float(np.median(np.abs(np.asarray(residual_values) - np.median(residual_values)))), 3),
            "stations": len(clean),
            "eligibleStations": eligible_station_count,
            "requiredStations": required_support,
            "supportRatio": round(len(clean) / max(1, eligible_station_count), 3),
            "method": "malla de tiempos de origen P · profundidad de búsqueda 10 km · velocidad cortical promedio",
        }
    except Exception:
        return None


def _solution_from_p_grid_association(association: dict[str, Any]) -> dict[str, Any] | None:
    """Convert an accepted PyOcto association into a fast provisional epicentre.

    PyOcto has already performed the space-time association. This adapter must
    not apply a stricter, undocumented residual threshold than PyOcto itself;
    doing so left valid candidates without a location and prevented magnitude
    processing from ever starting.
    """
    if not isinstance(association, dict):
        return None

    def reject(reason: str):
        association["preliminarySolutionError"] = reason
        return None

    try:
        picks = list(association.get("picks") or [])
        p_picks = [row for row in picks if str(row.get("phase", "P")).upper() == "P"]
        s_picks = [row for row in picks if str(row.get("phase", "")).upper() == "S"]
        required = max(5, int(association.get("requiredStations", 5) or 5))
        p_station_keys = {
            (str(row.get("network", "")), str(row.get("station", ""))) for row in p_picks
        }
        p_station_keys.discard(("", ""))
        station_count = int(association.get("stations", len(p_station_keys)) or 0)
        rms = float(association.get("originSpreadRmsSeconds", 999.0))
        if association.get("engine") == "pyocto":
            max_allowed_rms = float(association.get("maxResidualRmsSeconds", 6.25) or 6.25)
            max_allowed_rms = min(10.0, max(6.0, max_allowed_rms))
        else:
            max_allowed_rms = 3.5
        if len(p_station_keys) < required or station_count < required:
            return reject(f"PyOcto entregó {len(p_station_keys)} estaciones P; se requieren {required}.")
        if not math.isfinite(rms) or rms > max_allowed_rms:
            return reject(f"RMS de asociación {rms:.2f} s supera el límite {max_allowed_rms:.2f} s.")

        latitude = float(association["latitudeSeed"])
        longitude = float(association["longitudeSeed"])
        origin_time = str(association["originTimeSeed"])
        origin_epoch = parse_utc(origin_time).timestamp()
        if not (-60.0 <= latitude <= -15.0 and -115.0 <= longitude <= -65.0):
            return reject(f"Coordenadas semilla fuera del dominio Chile: {latitude:.3f}, {longitude:.3f}.")
        if not math.isfinite(origin_epoch):
            return reject("El tiempo de origen semilla no es válido.")

        station_geometry = []
        azimuths = []
        seen_stations = set()
        for pick in p_picks:
            key = (str(pick.get("network", "")), str(pick.get("station", "")))
            if key in seen_stations or key == ("", ""):
                continue
            try:
                slat, slon = float(pick["latitude"]), float(pick["longitude"])
                elevation = float(pick.get("elevation", 0) or 0)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not (math.isfinite(slat) and math.isfinite(slon) and -90 <= slat <= 90 and -180 <= slon <= 180):
                continue
            seen_stations.add(key)
            distance = _haversine_km(latitude, longitude, slat, slon)
            dlon = math.radians(slon - longitude)
            y = math.sin(dlon) * math.cos(math.radians(slat))
            x = (math.cos(math.radians(latitude)) * math.sin(math.radians(slat))
                 - math.sin(math.radians(latitude)) * math.cos(math.radians(slat)) * math.cos(dlon))
            azimuth = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
            azimuths.append(azimuth)
            station_geometry.append({
                "network": key[0], "station": key[1],
                "distanceKm": round(distance, 1), "azimuthDeg": round(azimuth, 1),
                "elevationM": round(elevation, 1),
            })
        if len(seen_stations) < required:
            return reject(f"Solo {len(seen_stations)} estaciones tienen coordenadas utilizables; se requieren {required}.")

        azimuths.sort()
        circular = azimuths + ([azimuths[0] + 360.0] if azimuths else [])
        gap = max((circular[i + 1] - circular[i] for i in range(len(circular) - 1)), default=360.0)
        is_pyocto = association.get("engine") == "pyocto"
        method = str(association.get("method") or ("PyOcto" if is_pyocto else "asociación P"))
        return {
            "latitude": round(latitude, 4), "longitude": round(longitude, 4),
            "depthKm": 10.0, "depthConstrained": True, "depthConstraintKm": 10.0,
            "depthConstraintReason": "Profundidad provisional fijada a 10 km; no es una profundidad medida. Se requiere inversión con modelo regional y fases S observadas.",
            "originTime": datetime.fromtimestamp(origin_epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "rmsSeconds": round(rms, 3), "azimuthalGapDeg": round(gap, 1),
            "quality": "Epicentro horizontal preliminar PyOcto · pendiente de refinamiento TauP" if is_pyocto else "Solución horizontal preliminar P-only · baja confianza",
            "lowConfidence": True, "model": "PyOcto regional 0D (semilla)" if is_pyocto else "asociación P",
            "travelTimeEngine": method,
            "usedPicks": len(p_picks) + len(s_picks), "usedStations": len(seen_stations),
            "picksP": len(p_picks), "picksS": len(s_picks),
            "stationGeometry": station_geometry, "conditionNumber": None,
            "depthAtSearchBoundary": False, "uncertainty": {
                "horizontalKm": None, "depthKm": None,
                "note": "La semilla de asociación no sustituye la inversión hipocentral con un modelo regional 1D y revisión de residuales.",
            },
            "residuals": [], "converged": True,
            "message": "Asociación preliminar de red aceptada; no equivale a una solución hipocentral oficial.",
            "warning": "Epicentro preliminar. Profundidad fijada provisionalmente a 10 km y magnitud experimental hasta calibración regional.",
        }
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return reject(f"No se pudo construir el epicentro preliminar: {type(exc).__name__}: {str(exc)[:160]}")


class _AutoNetworkAssociator:
    """Conservative multi-station association with asynchronous location and magnitude workers."""
    def __init__(self, emit, min_stations: int = 6, max_stations: int = MAX_EVENT_STATIONS, magnitude_callback=None,
                 association_window_seconds: int = 600, maximum_rms_seconds: float = 2.5,
                 maximum_gap_degrees: float = 270.0, magnitude_switch_threshold: float = 4.5,
                 minimum_candidate_ratio: float = 2.2):
        from collections import deque
        self.emit = emit
        self.magnitude_callback = magnitude_callback
        self.min_stations = max(2, min(20, int(min_stations)))
        self.max_stations = max(self.min_stations, min(MAX_EVENT_STATIONS, int(max_stations)))
        self.association_window_seconds = max(120, min(1500, int(association_window_seconds)))
        self.maximum_rms_seconds = max(0.8, min(4.0, float(maximum_rms_seconds)))
        self.maximum_gap_degrees = max(120.0, min(300.0, float(maximum_gap_degrees)))
        self.magnitude_switch_threshold = max(3.5, min(6.5, float(magnitude_switch_threshold)))
        self.minimum_candidate_ratio = max(1.8, min(10.0, float(minimum_candidate_ratio)))
        self.picks = deque(maxlen=500)
        self._solve_timer: threading.Timer | None = None
        self._solve_timer_lock = threading.Lock()
        self.attempted: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self.candidates: list[dict[str, Any]] = []
        self.last_attempt = 0.0
        self._lock = threading.Lock()
        self._solve_lock = threading.Lock()

    def _eligible_p_station_keys(self, rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
        eligible: set[tuple[str, str]] = set()
        for row in rows:
            if row.get("phase") != "P":
                continue
            try:
                ratio = float(row.get("candidateRatio", row.get("score", 0)) or 0)
            except (TypeError, ValueError):
                continue
            key = (str(row.get("network", "")), str(row.get("station", "")))
            if ratio >= self.minimum_candidate_ratio and all(key):
                eligible.add(key)
        return eligible

    def _best_p_cluster(self, recent: list[dict[str, Any]]) -> list[dict[str, Any]]:
        p_rows = sorted(
            [p for p in recent if p.get("phase") == "P" and float(p.get("candidateRatio", 0) or 0) >= 1.0],
            key=lambda p: parse_utc(p["time"]).timestamp(),
        )
        best: list[dict[str, Any]] = []
        best_score = -1.0
        for anchor in p_rows:
            anchor_t = parse_utc(anchor["time"]).timestamp()
            # Keep the event's first-arriving station as the temporal anchor.
            window = [p for p in p_rows if anchor_t - 1.5 <= parse_utc(p["time"]).timestamp() <= anchor_t + self.association_window_seconds]
            chosen: list[dict[str, Any]] = [anchor]
            seen = {(anchor["network"], anchor["station"])}
            # A station may have repeated triggers. Prefer the strongest one that
            # is compatible with every station already in this candidate cluster.
            by_station: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for row in window:
                key = (row["network"], row["station"])
                if key in seen:
                    continue
                by_station.setdefault(key, []).append(row)
            remaining = sorted(by_station.items(), key=lambda item: min(parse_utc(x["time"]).timestamp() for x in item[1]))
            for key, options in remaining:
                compatible = [row for row in options if all(_p_arrivals_pair_compatible(row, other) for other in chosen)]
                if not compatible:
                    continue
                selected = max(compatible, key=lambda row: float(row.get("candidateRatio", row.get("score", 0)) or 0))
                chosen.append(selected)
                seen.add(key)
            # Score encourages spatially coherent station coverage while keeping
            # high-ratio picks useful when two possible clusters have equal size.
            score = len(chosen) * 10.0 + sum(float(p.get("candidateRatio", 0) or 0) for p in chosen) * 0.01
            if score > best_score:
                best, best_score = chosen, score
        return best

    def _publish_network_candidate(self, cluster: list[dict[str, Any]], recent: list[dict[str, Any]] | None = None,
                                   association: dict[str, Any] | None = None):
        if not cluster:
            return
        # Attach observed S picks belonging to the already-associated P picks.
        # Predicted S arrivals are never inserted as observations.
        observed_cluster = list(cluster)
        recent = recent or cluster
        for p_pick in cluster:
            p_epoch = parse_utc(p_pick["time"]).timestamp()
            matching_s = [row for row in recent if row.get("phase") == "S"
                          and (row["network"], row["station"]) == (p_pick["network"], p_pick["station"])
                          and 0.8 <= parse_utc(row["time"]).timestamp() - p_epoch <= 180.0]
            if matching_s:
                observed_cluster.append(max(matching_s, key=lambda row: float(row.get("candidateRatio", row.get("score", 0)) or 0)))
        station_rows: dict[tuple[str, str], dict[str, Any]] = {}
        for pick in observed_cluster:
            key = (pick["network"], pick["station"])
            row = station_rows.setdefault(key, {
                "network": pick["network"], "station": pick["station"],
                "latitude": float(pick["latitude"]), "longitude": float(pick["longitude"]),
                "phases": [],
            })
            if pick["phase"] not in row["phases"]:
                row["phases"].append(pick["phase"])
        if len(station_rows) < self.min_stations:
            return

        p_rows = [p for p in cluster if p.get("phase") == "P"]
        first_arrival = min(parse_utc(p["time"]).timestamp() for p in p_rows)
        station_ids = set(station_rows)
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        candidate = {
            "id": None,
            "status": "network_candidate",
            "detectedAt": now_iso,
            "firstArrival": datetime.fromtimestamp(first_arrival, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "stationCount": len(station_rows),
            "pickCount": len(observed_cluster),
            "minimumStations": int((association or {}).get("requiredStations", self.min_stations)),
            "configuredMinimumStations": self.min_stations,
            "maximumStations": self.max_stations,
            "associationSupport": {
                "stations": int((association or {}).get("stations", len(station_rows))),
                "eligibleStations": int((association or {}).get("eligibleStations", len(station_rows))),
                "requiredStations": int((association or {}).get("requiredStations", self.min_stations)),
                "supportRatio": float((association or {}).get("supportRatio", 1.0)),
                "rmsSeconds": (float(association["originSpreadRmsSeconds"]) if association else None),
            },
            "pCount": len({(p["network"], p["station"]) for p in p_rows}),
            "sCount": len([p for p in observed_cluster if p.get("phase") == "S"]),
            "stationLocations": list(station_rows.values()),
            "picks": observed_cluster[:80],
            "solution": None,
            "associationMethod": (association or {}).get("method", "malla de tiempos de origen P") if self.min_stations >= 5 else "compatibilidad temporal/espacial de baja estación",
            "locationAttempt": {
                "status": "semilla_rechazada" if (association or {}).get("preliminarySolutionError") else "validando_origen",
                "stations": len(station_rows),
                "pCount": len({(p["network"], p["station"]) for p in p_rows}),
                "sCount": len([p for p in observed_cluster if p.get("phase") == "S"]),
                "sStations": len({(p["network"], p["station"]) for p in observed_cluster if p.get("phase") == "S"}),
                "message": (
                    f"Hipótesis de origen común encontrada: {len(station_rows)} estaciones de "
                    f"{int((association or {}).get('eligibleStations', len(station_rows)))} candidatas; "
                    f"RMS {float((association or {}).get('originSpreadRmsSeconds', 0.0)):.2f} s. "
                    + (
                        f"Hay fases S observadas en {len({(p['network'], p['station']) for p in observed_cluster if p.get('phase') == 'S'})} estaciones; "
                        "intentando estimar la profundidad."
                        if len({(p['network'], p['station']) for p in observed_cluster if p.get('phase') == 'S'}) >= 3
                        else "Calculando epicentro preliminar; profundidad fijada a 10 km porque faltan fases S en tres estaciones independientes."
                    )
                ) if association and not association.get("preliminarySolutionError") else (
                    f"PyOcto asoció las fases, pero no se pudo publicar el epicentro preliminar: {association.get('preliminarySolutionError')}. Se intentará la inversión TauP con los picks asociados."
                    if association else "La red detectó actividad compatible. Iniciando evaluación de localización."
                )
            },
            "magnitude": {"status": "not_calculated", "ML": None, "Mw": None, "Mww": None,
                          "preferred": None, "message": "No calculada: todavía no existe un epicentro válido. El cálculo comenzará automáticamente al obtener una solución preliminar."},
            "reviewStatus": "Posible actividad sísmica · hipótesis P coherente en evaluación; todavía no es un terremoto confirmado.",
        }
        with self._lock:
            match_index = None
            for index, old in enumerate(self.events):
                if old.get("status") not in {"network_candidate", "location_failed"}:
                    continue
                old_stations = {(x.get("network"), x.get("station")) for x in old.get("stationLocations", [])}
                try:
                    old_first = parse_utc(old.get("firstArrival")).timestamp()
                except Exception:
                    continue
                overlap = len(old_stations & station_ids)
                # Continue the same candidate as additional stations arrive.
                if abs(old_first - first_arrival) <= 40.0 and overlap >= 1:
                    match_index = index
                    break
            if match_index is not None:
                old = self.events[match_index]
                candidate["id"] = old["id"]
                candidate["createdAt"] = old.get("createdAt", old.get("detectedAt"))
                self.events[match_index] = candidate
            else:
                first_station = min(station_ids)
                candidate["id"] = f"ACT-{int(first_arrival * 1000)}-{first_station[0]}-{first_station[1]}"
                candidate["createdAt"] = now_iso
                self.events.append(candidate)
                self.events = self.events[-50:]
        self.emit({"type": "candidate", "candidate": candidate})
        return candidate["id"]

    def _update_unlocated_candidate(self, selected: list[dict[str, Any]], diagnostic: dict[str, Any], terminal: bool = True):
        """Update the matching no-location candidate; never leave it pending forever."""
        selected_ids = {(str(row.get("network", "")), str(row.get("station", ""))) for row in selected}
        selected_ids.discard(("", ""))
        p_times = [parse_utc(row["time"]).timestamp() for row in selected
                   if str(row.get("phase", "P")).upper() == "P" and row.get("time")]
        selected_first = min(p_times) if p_times else None
        updated = None
        with self._lock:
            best_index, best_score = None, 0
            for index, candidate in enumerate(self.events):
                if candidate.get("status") not in {"network_candidate", "location_failed"}:
                    continue
                candidate_ids = {(str(row.get("network", "")), str(row.get("station", "")))
                                 for row in candidate.get("stationLocations", [])}
                overlap = len(candidate_ids & selected_ids)
                if overlap < min(2, max(1, len(selected_ids))):
                    continue
                if selected_first is not None:
                    try:
                        candidate_first = parse_utc(candidate.get("firstArrival")).timestamp()
                        if abs(candidate_first - selected_first) > 120.0:
                            continue
                    except Exception:
                        pass
                if overlap > best_score:
                    best_index, best_score = index, overlap
            if best_index is not None:
                candidate = self.events[best_index]
                now_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                state = "location_failed" if terminal else "network_candidate"
                attempt = {**diagnostic, "terminal": bool(terminal), "updatedAt": now_iso}
                candidate["status"] = state
                candidate["locationAttempt"] = attempt
                candidate["magnitude"] = {
                    "status": "not_calculated", "ML": None, "Mw": None, "Mww": None,
                    "preferred": None,
                    "message": ("No calculada: no se obtuvo una localización epicentral válida. "
                                "La aplicación no asigna una magnitud sin coordenadas y distancias de estación."),
                }
                candidate["reviewStatus"] = (
                    "Candidata sin localización. No se calculó magnitud porque faltan coordenadas epicentrales válidas. "
                    + str(diagnostic.get("message", "Revisar diagnóstico de localización."))
                )
                updated = json.loads(json.dumps(candidate))
        if updated:
            self.emit({"type": "candidate", "candidate": updated})
        return updated

    def add(self, pick: dict[str, Any]):
        with self._lock:
            t = parse_utc(pick["time"]).timestamp()
            for old in self.picks:
                if (old["network"], old["station"], old["phase"]) == (pick["network"], pick["station"], pick["phase"]):
                    if abs(parse_utc(old["time"]).timestamp() - t) <= 5:
                        return
            self.picks.append(pick)
            newest = max((parse_utc(row["time"]).timestamp() for row in self.picks), default=t)
            self.picks = type(self.picks)(
                [row for row in self.picks if parse_utc(row["time"]).timestamp() >= newest - self.association_window_seconds - 60], maxlen=500
            )
            recent = list(self.picks)
            raw_p_stations = {(p["network"], p["station"]) for p in recent if p.get("phase") == "P"}
            eligible_p_stations = self._eligible_p_station_keys(recent)
            required_support = max(self.min_stations, int(math.ceil(len(eligible_p_stations) * 0.30)))
        if self.min_stations >= 5:
            # Do not count raw STA/LTA triggers as an event. The grid association
            # inside _try_solve must find a compact common-origin hypothesis first.
            self.emit({
                "type": "association", "status": "collecting", "stations": 0,
                "rawStations": len(eligible_p_stations), "candidateStations": len(raw_p_stations),
                "minimum": required_support, "maximum": self.max_stations, "picks": len(recent),
                "message": (
                    f"{len(raw_p_stations)} estaciones han producido candidatos P; "
                    f"{len(eligible_p_stations)} superan la relación STA/LTA mínima. No se declara un evento "
                    "hasta encontrar un origen común que explique al menos el 30 % de las estaciones "
                    f"válidas: se necesitan {required_support} coincidencias coherentes."
                ),
            })
            self._schedule_solve()
            return

        # Legacy low-station mode remains available only to internal/manual tests;
        # the public monitor UI now enforces a minimum of five stations.
        best_cluster = self._best_p_cluster(recent)
        detected_stations = {(p["network"], p["station"]) for p in best_cluster}
        self.emit({
            "type": "association", "status": "collecting",
            "stations": len(detected_stations), "minimum": self.min_stations,
            "maximum": self.max_stations, "picks": len(best_cluster),
            "message": f"{len(detected_stations)} de {self.min_stations} estaciones con llegadas P temporal y espacialmente compatibles.",
        })
        if len(detected_stations) >= self.min_stations:
            self._publish_network_candidate(best_cluster, recent)
        self._try_solve()

    def _publish_preliminary_grid_event(self, association: dict[str, Any]) -> str | None:
        """Publish a fast, explicitly provisional P-only epicentre before TauP refinement.

        This keeps the operator from staring at a station cloud while a slower
        inversion runs. The solution is a coarse grid estimate with fixed depth,
        not a confirmed hypocentre or an official magnitude.
        """
        solution = _solution_from_p_grid_association(association)
        if not solution:
            return None
        picks = list(association.get("picks") or [])
        if not picks:
            return None
        first_arrival_epoch = min(parse_utc(row["time"]).timestamp() for row in picks if row.get("phase") == "P")
        now_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        first_arrival = datetime.fromtimestamp(first_arrival_epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        latitude, longitude = float(solution["latitude"]), float(solution["longitude"])
        event = {
            "id": f"SC-P-{int(first_arrival_epoch)}-{latitude:+.2f}-{longitude:+.2f}",
            "detectedAt": now_iso,
            "firstArrival": first_arrival,
            "status": "preliminar_baja_confianza",
            "stationCount": int(association.get("stations", len(picks))),
            "pickCount": len(picks),
            "minimumStations": int(association.get("requiredStations", self.min_stations)),
            "maximumStations": self.max_stations,
            "solution": solution,
            "picks": picks,
            "pCount": len({(row.get("network"), row.get("station")) for row in picks if str(row.get("phase", "P")).upper() == "P"}),
            "sCount": len({(row.get("network"), row.get("station")) for row in picks if str(row.get("phase", "")).upper() == "S"}),
            "associationMethod": association.get("method", "malla P-only"),
            "locationRefinement": {
                "status": "running",
                "message": "Epicentro horizontal preliminar obtenido por asociación de red. Refinamiento TauP en segundo plano; profundidad fijada provisionalmente a 10 km, no medida.",
            },
            "magnitude": {
                "status": "processing", "threshold": self.magnitude_switch_threshold,
                "branch": "ML preliminar en evaluación", "ML": None, "Mw": None, "Mww": None,
                "preferred": None,
                "message": "Epicentro horizontal preliminar disponible. Se inicia ahora ML con amplitudes Wood–Anderson y respuestas instrumentales; profundidad fijada provisionalmente a 10 km.",
            },
            "reviewStatus": "Hipótesis automática preliminar de baja confianza. Profundidad fijada provisionalmente a 10 km; requiere refinamiento y revisión.",
            "magnitudeEligibility": "preliminary_fixed_depth",
            "locationConfidence": "low",
        }
        chosen_id = event["id"]
        updated = False
        publish_event = True
        start_magnitude = True
        with self._lock:
            selected_ids = {(row.get("network"), row.get("station")) for row in picks}
            # Reuse a matching event regardless of whether its first refinement
            # has finished. A completed event stays visible instead of being
            # replaced by a fresh coarse-grid marker every eight seconds.
            for index, previous in enumerate(self.events):
                try:
                    previous_first = parse_utc(previous.get("firstArrival")).timestamp()
                except Exception:
                    continue
                previous_ids = {
                    (row.get("network"), row.get("station"))
                    for row in previous.get("picks", []) if row.get("phase") == "P"
                }
                overlap = len(selected_ids & previous_ids)
                if abs(previous_first - first_arrival_epoch) <= 90.0 and overlap >= max(3, self.min_stations // 2):
                    chosen_id = str(previous.get("id"))
                    event["id"] = chosen_id
                    if previous.get("locationRefinement", {}).get("status") in {"completed", "fixed_depth", "preliminary"}:
                        # Keep the refined solution while allowing a better solve
                        # from the expanded pick set to update it in the background.
                        publish_event = False
                        start_magnitude = False
                    else:
                        event["updatedFrom"] = previous.get("detectedAt")
                        self.events[index] = event
                        updated = True
                    break
            else:
                self.events.append(event)
                self.events = self.events[-50:]
        if publish_event:
            self.emit({"type": "event", "event": event, "updated": updated})
        # Start the first magnitude pass from the already available P windows.
        # It runs independently of TauP refinement; if a refined event arrives
        # while this pass is active, _start_event_magnitude queues that revision.
        if start_magnitude and self.magnitude_callback:
            try:
                self.magnitude_callback(event)
            except Exception as exc:
                self.emit({"type": "magnitude", "eventId": chosen_id,
                           "magnitude": {"status": "error", "ML": None, "Mw": None, "Mww": None,
                                         "preferred": None, "message": f"No se pudo iniciar el cálculo preliminar de magnitud: {str(exc)[:140]}"}})
        elif start_magnitude:
            missing_worker = {
                "status": "not_calculated", "ML": None, "Mw": None, "Mww": None,
                "preferred": None, "message": "No calculada: el trabajador de magnitud no está configurado en esta sesión.",
            }
            event["magnitude"] = missing_worker
            self.emit({"type": "magnitude", "eventId": chosen_id, "magnitude": missing_worker})
        return chosen_id

    def _update_preliminary_location_status(self, event_id: str | None, diagnostic: dict[str, Any]):
        if not event_id:
            return
        updated_event = None
        with self._lock:
            for event in self.events:
                if event.get("id") == event_id:
                    current_status = event.get("locationRefinement", {}).get("status")
                    if current_status in {"completed", "fixed_depth", "preliminary"}:
                        return
                    status = "grid_only" if diagnostic.get("status") in {"sin_solucion", "debil", "localization_exception"} else "running"
                    event["locationRefinement"] = {
                        "status": status,
                        "message": diagnostic.get("message", "El refinamiento no produjo una solución adicional; se conserva la localización preliminar de la asociación."),
                    }
                    event["locationAttempt"] = diagnostic
                    if status == "grid_only":
                        event["reviewStatus"] = "Se conserva el epicentro horizontal preliminar de la asociación. Profundidad fijada a 10 km; no es una profundidad medida."
                    updated_event = dict(event)
                    break
        if updated_event:
            self.emit({"type": "event", "event": updated_event, "updated": True})

    def _schedule_solve(self):
        """Schedule a bounded association pass without starving under continuous picks."""
        with self._solve_timer_lock:
            if self._solve_timer is not None and self._solve_timer.is_alive():
                return
            # _try_solve applies an 8-second throttle itself. Do not cancel/restart
            # this timer for every incoming pick; a busy network must still be solved.
            self._solve_timer = threading.Timer(1.0, self._try_solve)
            self._solve_timer.daemon = True
            self._solve_timer.start()

    def _try_solve(self, force: bool = False):
        now = time.time()
        if (not force and now - self.last_attempt < 8) or self._solve_lock.locked():
            return
        with self._lock:
            if (not force and now - self.last_attempt < 8) or self._solve_lock.locked():
                return
            recent = list(self.picks)
            if self.min_stations >= 5:
                self.last_attempt = now

        p_association = None
        preliminary_event_id = None
        association_engine = "pyocto"
        if self.min_stations >= 5:
            try:
                p_association, engine_diag = associate_with_pyocto(
                    recent, min_stations=self.min_stations,
                    minimum_ratio=self.minimum_candidate_ratio,
                )
            except PyOctoUnavailable as exc:
                # Fail closed: do not silently publish events from the old
                # home-grown grid if the external scientific engine is absent.
                self.emit({
                    "type": "association", "status": "engine_unavailable", "engine": "PyOcto",
                    "stations": 0, "minimum": self.min_stations,
                    "message": f"El motor PyOcto no está disponible; la asociación automática queda detenida para evitar resultados del motor antiguo. Detalle: {str(exc)[:180]}",
                })
                return
            except Exception as exc:
                self.emit({
                    "type": "association", "status": "engine_error", "engine": "PyOcto",
                    "stations": 0, "minimum": self.min_stations,
                    "message": f"PyOcto falló durante la asociación: {str(exc)[:220]}. No se promocionará la malla de respaldo como resultado equivalente.",
                })
                return

            if not p_association:
                raw_keys = {(p.get("network"), p.get("station")) for p in recent if p.get("phase") == "P"}
                eligible_keys = self._eligible_p_station_keys(recent)
                regional_required = int(engine_diag.get("requiredStations", self.min_stations))
                message = engine_diag.get("message") or (
                    f"{len(raw_keys)} estaciones generaron candidatos P; {len(eligible_keys)} superan "
                    f"la relación STA/LTA. PyOcto aún no encuentra una asociación en una región con "
                    f"{regional_required} estaciones como mínimo."
                )
                self.emit({
                    "type": "association", "status": "collecting", "engine": association_engine,
                    "stations": 0, "minimum": regional_required, "maximum": self.max_stations,
                    "picks": len(recent), "rawStations": len(eligible_keys),
                    "candidateStations": len(raw_keys), "engineDiagnostics": engine_diag,
                    "message": message,
                })
                return
            p_cluster = p_association["picks"]
            self.emit({
                "type": "association", "status": "coherent", "engine": p_association.get("engine", association_engine),
                "stations": p_association["stations"],
                "minimum": p_association["requiredStations"],
                "maximum": self.max_stations,
                "rawStations": p_association["eligibleStations"],
                "picks": len(p_cluster),
                "message": (
                    f"PyOcto encontró un origen regional: {p_association['stations']} de "
                    f"{p_association['eligibleStations']} estaciones candidatas "
                    f"({p_association['supportRatio'] * 100:.0f} %); "
                    f"RMS de residuales {p_association['originSpreadRmsSeconds']:.2f} s. "
                    "TauP iasp91 intentará refinar la ubicación."
                ),
            })
        else:
            p_cluster = self._best_p_cluster(recent)

        if len({(p["network"], p["station"]) for p in p_cluster}) < self.min_stations:
            return

        selected: list[dict[str, Any]] = []
        # In the public PyOcto path, trust only its event assignments. The
        # legacy low-station branch is retained for internal compatibility
        # tests and may still pair observed S picks from the same short window.
        s_pick_pool = p_cluster if p_association else recent
        for p_pick in sorted(
            (row for row in p_cluster if str(row.get("phase", "P")).upper() == "P"),
            key=lambda row: row["time"],
        ):
            selected.append(p_pick)
            p_time = parse_utc(p_pick["time"]).timestamp()
            # Use only S arrivals that PyOcto explicitly assigned to this
            # same event. Pulling a high-ratio S trigger from the raw network
            # window can attach coda/noise or a different earthquake to this P.
            matching_s = [
                row for row in s_pick_pool
                if str(row.get("phase", "")).upper() == "S"
                and (row["network"], row["station"]) == (p_pick["network"], p_pick["station"])
                and 0.8 <= parse_utc(row["time"]).timestamp() - p_time <= 180.0
            ]
            if matching_s:
                selected.append(min(
                    matching_s,
                    key=lambda row: parse_utc(row["time"]).timestamp() - p_time,
                ))

        station_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in selected:
            station_rows.setdefault((row["network"], row["station"]), []).append(row)
        if len(station_rows) < self.min_stations:
            return
        if len(station_rows) > self.max_stations:
            ranked = sorted(
                station_rows.items(),
                key=lambda item: max(float(p.get("candidateRatio", p.get("score", 0)) or 0) for p in item[1])
                    + (0.12 if any(p["phase"] == "S" for p in item[1]) else 0),
                reverse=True,
            )[:self.max_stations]
            station_rows = dict(ranked)
        selected = [pick for rows in station_rows.values() for pick in rows]
        p_count = sum(1 for pick in selected if pick.get("phase") == "P")
        s_count = sum(1 for pick in selected if pick.get("phase") == "S")
        s_station_count = len({(pick["network"], pick["station"]) for pick in selected if pick.get("phase") == "S"})
        # Start a fixed-depth horizontal solution from P arrivals alone when
        # three or more stations participate. With only two stations, wait for
        # at least one observed S arrival because two P times are underdetermined.
        if p_count < self.min_stations:
            return
        if s_count < 1 and len(station_rows) < 3:
            return

        signature = "|".join(sorted(
            f"{pick['network']}.{pick['station']}.{pick['phase']}.{pick['time']}" for pick in selected
        ))
        with self._lock:
            if signature in self.attempted or not self._solve_lock.acquire(blocking=False):
                return
            if len(self.attempted) > 2000:
                self.attempted.clear()
            self.attempted.add(signature)
            self.last_attempt = now
        # Publish only after the full pick set passes the solve gates and the
        # signature is new. This prevents duplicate preliminary markers on every
        # subsequent association refresh.
        if p_association:
            preliminary_event_id = self._publish_preliminary_grid_event(p_association)
            if preliminary_event_id is None:
                self._publish_network_candidate(p_cluster, recent, p_association)
        diagnostic = {
            "status": "localizando",
            "engine": p_association.get("engine", association_engine) if p_association else "manual",
            "stations": len(station_rows), "picks": len(selected),
            "minimum": int((p_association or {}).get("requiredStations", self.min_stations)),
            "maximum": self.max_stations,
            "rawStations": int((p_association or {}).get("eligibleStations", len(station_rows))),
            "pCount": p_count, "sCount": s_count, "sStationCount": s_station_count,
            "message": (
                (f"La asociación PyOcto es válida, pero no se pudo publicar la semilla preliminar: {p_association.get('preliminarySolutionError')}. "
                 if p_association and p_association.get("preliminarySolutionError") else "")
                + (
                    f"Iniciando localización horizontal preliminar con {p_count} fases P. La profundidad queda fijada a 10 km; "
                    "se requieren fases S observadas en al menos tres estaciones independientes para estimarla."
                    if s_station_count < 3 else
                    f"Iniciando inversión con {p_count} fases P y {s_count} fases S en {s_station_count} estaciones; "
                    "se intentará estimar también la profundidad."
                )
            ),
            "preliminarySeedError": (p_association or {}).get("preliminarySolutionError"),
        }
        selected_ids = {(p["network"], p["station"]) for p in selected}
        with self._lock:
            for candidate in self.events:
                if candidate.get("status") != "network_candidate":
                    continue
                candidate_ids = {(x.get("network"), x.get("station")) for x in candidate.get("stationLocations", [])}
                if len(candidate_ids & selected_ids) >= min(self.min_stations, 2):
                    candidate["locationAttempt"] = diagnostic
                    self.emit({"type": "candidate", "candidate": candidate})
                    break
        self.emit({"type": "association", **diagnostic})
        thread = threading.Thread(
            target=self._solve_cluster,
            args=(selected, len(station_rows), p_association, preliminary_event_id),
            name="sismo-auto-location", daemon=True,
        )
        thread.start()

    def _solve_cluster(self, selected: list[dict[str, Any]], station_count: int,
                       p_association: dict[str, Any] | None = None,
                       preliminary_event_id: str | None = None):
        try:
            solver_picks = [PickInput(
                network=p["network"], station=p["station"], latitude=p["latitude"],
                longitude=p["longitude"], elevation=p.get("elevation", 0),
                phase=p["phase"], time=p["time"], source="auto", confirmed=True,
            ) for p in selected]
            try:
                if p_association:
                    solution = locate_solution(solver_picks, "iasp91", initial_guess=p_association)
                else:
                    solution = locate_solution(solver_picks, "iasp91")
            except Exception as exc:
                detail = getattr(exc, "detail", None) or str(exc) or exc.__class__.__name__
                solution = None
                if p_association and p_association.get("stations", 0) >= self.min_stations and p_association.get("originSpreadRmsSeconds", 999) <= float(p_association.get("maxResidualRmsSeconds", 6.25) if p_association.get("engine") == "pyocto" else 3.5):
                    solution = _solution_from_p_grid_association(p_association)
                if solution is None:
                    diagnostic = {
                        "status": "sin_solucion",
                        "message": (f"TauP no obtuvo una solución: {str(detail)[:150]}. "
                                    + ("Se conserva el epicentro preliminar ya publicado; la magnitud continúa con datos de amplitud disponibles."
                                       if preliminary_event_id else
                                       "No se pudo construir un epicentro preliminar desde la asociación; no se calculará magnitud sin una ubicación válida.")),
                        "stations": station_count,
                        "picks": len(selected),
                        "seedError": (p_association or {}).get("preliminarySolutionError"),
                    }
                    self.emit({"type": "association", **diagnostic})
                    self._update_preliminary_location_status(preliminary_event_id, diagnostic)
                    if preliminary_event_id:
                        return
                    self._update_unlocated_candidate(selected, diagnostic, terminal=True)
                    return
            condition = solution.get("conditionNumber")
            fixed_depth_preliminary = bool(solution.get("depthConstrained"))
            lat_value = float(solution.get("latitude", math.nan))
            lon_value = float(solution.get("longitude", math.nan))
            depth_value = float(solution.get("depthKm", math.nan))
            rms_value = float(solution.get("rmsSeconds", 999.0))
            # Do not throw away a useful preliminary epicentre merely because
            # the strict quality grade is weak. The UI must show location/depth
            # with an explicit confidence flag and still launch magnitude work.
            physically_plausible = bool(
                solution.get("converged")
                and math.isfinite(lat_value) and math.isfinite(lon_value) and math.isfinite(depth_value)
                and -60.0 <= lat_value <= -15.0 and -115.0 <= lon_value <= -65.0
                and 0.0 <= depth_value <= 700.0 and rms_value <= 6.0
            )
            robust_quality = bool(
                physically_plausible and not fixed_depth_preliminary
                and condition is not None and condition < 1e6
                and not solution.get("depthAtSearchBoundary")
                and rms_value <= self.maximum_rms_seconds
                and solution.get("azimuthalGapDeg", 360) <= self.maximum_gap_degrees
                and solution.get("usedStations", 0) >= 4
            )
            accepted = bool(
                physically_plausible
                and self.min_stations <= solution.get("usedStations", 0) <= self.max_stations
            )
            if (not accepted and p_association
                    and p_association.get("stations", 0) >= self.min_stations
                    and p_association.get("originSpreadRmsSeconds", 999) <= float(p_association.get("maxResidualRmsSeconds", 6.25) if p_association.get("engine") == "pyocto" else 3.5)):
                grid_solution = _solution_from_p_grid_association(p_association)
                if grid_solution and self.min_stations <= grid_solution.get("usedStations", 0) <= self.max_stations:
                    solution = grid_solution
                    condition = None
                    fixed_depth_preliminary = True
                    lat_value = float(solution["latitude"])
                    lon_value = float(solution["longitude"])
                    depth_value = float(solution["depthKm"])
                    rms_value = float(solution["rmsSeconds"])
                    physically_plausible = True
                    robust_quality = False
                    accepted = True
            if not accepted:
                diagnostic = {
                    "status": "debil", "message": (
                        "La red detectó actividad, pero la inversión no produjo una coordenada plausible "
                        "con residuales suficientemente acotados. La detección permanece como candidata."
                    ),
                    "stations": station_count, "picks": len(selected),
                    "rmsSeconds": solution.get("rmsSeconds"),
                    "azimuthalGapDeg": solution.get("azimuthalGapDeg"),
                    "conditionNumber": solution.get("conditionNumber"),
                    "quality": solution.get("quality"),
                    "depthConstrained": solution.get("depthConstrained", False),
                }
                self.emit({"type": "association", **diagnostic})
                self._update_preliminary_location_status(preliminary_event_id, diagnostic)
                if preliminary_event_id:
                    return
                self._update_unlocated_candidate(selected, diagnostic, terminal=True)
                return
            origin = solution["originTime"]
            lat = float(solution["latitude"])
            lon = float(solution["longitude"])
            origin_ts = parse_utc(origin).timestamp()
            detected_event = None
            with self._lock:
                duplicate_index = None
                if preliminary_event_id:
                    duplicate_index = next((i for i, row in enumerate(self.events)
                                            if row.get("id") == preliminary_event_id), None)
                selected_station_ids = {(p["network"], p["station"]) for p in selected}
                selected_first_arrival = min(parse_utc(p["time"]).timestamp() for p in selected if p.get("phase") == "P")
                candidate_index = None
                for index, old in enumerate(self.events):
                    if preliminary_event_id and old.get("id") == preliminary_event_id:
                        continue
                    if old.get("status") == "network_candidate":
                        old_ids = {(x.get("network"), x.get("station")) for x in old.get("stationLocations", [])}
                        try:
                            old_first = parse_utc(old.get("firstArrival")).timestamp()
                        except Exception:
                            continue
                        if abs(old_first - selected_first_arrival) <= 45.0 and len(old_ids & selected_station_ids) >= 1:
                            candidate_index = index
                            continue
                    old_solution = old.get("solution", {})
                    try:
                        old_ts = parse_utc(old_solution["originTime"]).timestamp()
                        old_lat, old_lon = float(old_solution["latitude"]), float(old_solution["longitude"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    mean_lat = math.radians((lat + old_lat) / 2.0)
                    dy = (lat - old_lat) * 111.32
                    dx = (lon - old_lon) * 111.32 * math.cos(mean_lat)
                    horizontal_km = math.hypot(dx, dy)
                    # A duplicate must agree in both origin time and epicentral area.
                    # This avoids merging two distinct earthquakes that happen close in time.
                    if abs(old_ts - origin_ts) <= 45 and horizontal_km <= 75:
                        duplicate_index = index
                        break

                event = {
                    "id": preliminary_event_id or f"SC-{int(origin_ts)}-{lat:+.2f}-{lon:+.2f}",
                    "detectedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "status": "preliminar" if robust_quality else "preliminar_baja_confianza",
                    "stationCount": solution.get("usedStations", station_count),
                    "pickCount": solution.get("usedPicks", len(selected)),
                    "minimumStations": self.min_stations,
                    "maximumStations": self.max_stations,
                    "solution": solution,
                    "picks": selected,
                    "locationRefinement": {
                        "status": "completed" if robust_quality else ("fixed_depth" if fixed_depth_preliminary else "preliminary"),
                        "message": ("Refinamiento de localización completado con modelo de tiempos de viaje." if robust_quality
                                    else "Se dispone de un epicentro preliminar. Revisar RMS, geometría y profundidad antes de interpretar."),
                    },
                    "magnitude": {
                        "status": "processing", "threshold": self.magnitude_switch_threshold,
                        "branch": "por determinar", "ML": None, "Mw": None, "Mww": None,
                        "preferred": None,
                        "message": "Calculando amplitudes Wood–Anderson y evaluando el método espectral.",
                    },
                    "reviewStatus": (
                        (solution.get("depthConstraintReason")
                         or ("Solo dos estaciones participaron; profundidad estimada con cuatro llegadas P/S y geometría de muy baja confianza."
                             if solution.get("usedStations", 0) <= 2 else
                             "La solución no cumple todos los criterios de calidad de una localización robusta.")) +
                        " La localización y la magnitud son preliminares; revisar antes de interpretar."
                    ) if not robust_quality else "Localización de red preliminar; revisar antes de interpretar.",
                    "magnitudeEligibility": ("preliminary_two_station" if station_count == 2
                                              else ("preliminary_fixed_depth" if fixed_depth_preliminary else "network_solution")),
                    "locationConfidence": "low" if not robust_quality else "provisional",
                }
                if preliminary_event_id and duplicate_index is not None:
                    previous_preliminary = self.events[duplicate_index]
                    event["id"] = previous_preliminary["id"]
                    event["associatedPreliminary"] = True
                    event["updateOf"] = previous_preliminary.get("detectedAt")
                    self.events[duplicate_index] = event
                elif candidate_index is not None:
                    previous_candidate = self.events[candidate_index]
                    event["id"] = previous_candidate["id"]
                    event["associatedCandidate"] = True
                    event["updateOf"] = previous_candidate.get("detectedAt")
                    self.events[candidate_index] = event
                    duplicate_index = candidate_index
                elif duplicate_index is not None:
                    previous = self.events[duplicate_index]
                    previous_solution = previous.get("solution", {})
                    new_is_better = (
                        event["stationCount"] > previous.get("stationCount", 0)
                        or (event["stationCount"] == previous.get("stationCount", 0)
                            and float(solution.get("rmsSeconds", 999)) < float(previous_solution.get("rmsSeconds", 999)))
                    )
                    if not new_is_better:
                        return
                    event["id"] = previous["id"]
                    event["updateOf"] = previous.get("detectedAt")
                    self.events[duplicate_index] = event
                else:
                    self.events.append(event)
                    self.events = self.events[-50:]
                detected_event = event
            self.emit({"type": "event", "event": detected_event, "updated": duplicate_index is not None})
            if self.magnitude_callback:
                try:
                    self.magnitude_callback(detected_event)
                except Exception as exc:
                    self.emit({"type": "magnitude", "eventId": detected_event["id"],
                               "magnitude": {"status": "error", "ML": None, "Mw": None, "Mww": None,
                                             "preferred": None, "message": f"No se pudo iniciar el cálculo de magnitud: {str(exc)[:160]}"}})
            else:
                self.emit({"type": "magnitude", "eventId": detected_event["id"],
                           "magnitude": {"status": "not_calculated", "ML": None, "Mw": None, "Mww": None,
                                         "preferred": None, "message": "No calculada: el trabajador de magnitud no está configurado en esta sesión."}})
        except Exception as exc:
            diagnostic = {
                "status": "localization_exception",
                "message": f"El proceso de localización terminó con un error no controlado: {type(exc).__name__}: {str(exc)[:180]}",
                "stations": station_count, "picks": len(selected),
            }
            self.emit({"type": "association", **diagnostic})
            self._update_preliminary_location_status(preliminary_event_id, diagnostic)
            if not preliminary_event_id:
                self._update_unlocated_candidate(selected, diagnostic, terminal=True)
        finally:
            self._solve_lock.release()


def _time_epoch(value: Any) -> float:
    timestamp = getattr(value, "timestamp", None)
    if callable(timestamp):
        return float(timestamp())
    if timestamp is not None:
        return float(timestamp)
    if isinstance(value, datetime):
        return float(value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp())
    return float(value)


def merge_waveform_buffer(existing: dict[str, Any] | None, data: np.ndarray,
                          start_ts: float, start_time: Any, sample_rate: float,
                          max_history_seconds: float = 720.0) -> dict[str, Any]:
    """Merge overlapping continuous or FDSN-poll waveform chunks by sample index.

    FDSN polling windows intentionally overlap. Replacing the entire buffer on
    every overlap discards the STA/LTA pre-event baseline and can miss P arrivals
    close to the start of a polling response. This helper keeps unseen samples,
    tolerates tiny gaps with zero padding and resets only for real discontinuities.
    """
    chunk = np.asarray(data, dtype=np.float32)
    sr = float(sample_rate)
    if not chunk.size:
        return existing or {"data": chunk, "start": start_time, "sr": sr,
                            "last_end": float(start_ts)}
    if existing is None or abs(float(existing.get("sr", sr)) - sr) > 1e-6:
        merged = {"data": chunk.copy(), "start": start_time, "sr": sr,
                  "last_end": float(start_ts) + len(chunk) / sr}
    else:
        old_data = np.asarray(existing["data"], dtype=np.float32)
        old_start = existing["start"]
        old_start_ts = _time_epoch(old_start)
        relative = int(round((float(start_ts) - old_start_ts) * sr))
        max_gap = max(1, int(round(sr * 2.0)))
        if relative > len(old_data) + max_gap:
            merged = {"data": chunk.copy(), "start": start_time, "sr": sr,
                      "last_end": float(start_ts) + len(chunk) / sr}
        elif relative >= 0:
            if relative > len(old_data):
                gap = relative - len(old_data)
                old_data = np.concatenate((old_data, np.zeros(gap, dtype=np.float32)))
            overlap = max(0, len(old_data) - relative)
            unseen = chunk[overlap:] if overlap < len(chunk) else np.asarray([], dtype=np.float32)
            combined = np.concatenate((old_data, unseen)) if unseen.size else old_data
            merged = {"data": combined, "start": old_start, "sr": sr,
                      "last_end": old_start_ts + len(combined) / sr}
        else:
            # An older chunk may prepend samples and extend the right edge.
            older_prefix = -relative
            if older_prefix < len(chunk):
                prefix = chunk[:older_prefix]
                overlap_count = min(len(old_data), len(chunk) - older_prefix)
                tail = chunk[older_prefix + overlap_count:]
                combined = np.concatenate((prefix, old_data, tail))
                merged = {"data": combined, "start": start_time, "sr": sr,
                          "last_end": float(start_ts) + len(combined) / sr}
            else:
                merged = {"data": chunk.copy(), "start": start_time, "sr": sr,
                          "last_end": float(start_ts) + len(chunk) / sr}

    max_samples = max(1, int(sr * float(max_history_seconds)))
    if len(merged["data"]) > max_samples:
        trim = len(merged["data"]) - max_samples
        merged["data"] = merged["data"][trim:]
        merged["start"] = merged["start"] + (trim / sr)
        merged["last_end"] = _time_epoch(merged["start"]) + len(merged["data"]) / sr
    return merged


def _station_channel_groups(station: dict[str, Any]) -> list[dict[str, Any]]:
    """Group exact channel codes by location for safe single-station FDSN GETs."""
    groups: dict[str, list[str]] = {}
    for channel in station.get("channels", []):
        code = str(channel.get("channel", "")).strip().upper()
        if len(code) != 3 or not code.isalnum():
            continue
        location = str(channel.get("location", "")).strip()
        groups.setdefault(location, [])
        if code not in groups[location]:
            groups[location].append(code)
    return [
        {"location": location, "channels": sorted(codes)}
        for location, codes in sorted(groups.items(), key=lambda item: (item[0] != "", item[0]))
        if codes
    ]


def _build_fdsn_bulk_batches(
    stations: list[dict[str, Any]], start_iso: str, end_iso: str,
    stations_per_batch: int = 8,
) -> list[dict[str, Any]]:
    """Build bounded FDSN POST requests and retain station metadata for GET fallback."""
    size = max(1, min(16, int(stations_per_batch)))
    batches: list[dict[str, Any]] = []
    for offset in range(0, len(stations), size):
        station_group = stations[offset:offset + size]
        lines: list[str] = []
        ids: list[str] = []
        selected: list[dict[str, Any]] = []
        for station in station_group:
            net = str(station.get("network", "")).strip()
            sta = str(station.get("station", "")).strip()
            groups = _station_channel_groups(station)
            if not net or not sta or not groups:
                continue
            ids.append(f"{net}.{sta}")
            selected.append(station)
            for group in groups:
                location = group["location"] or "--"
                for code in group["channels"]:
                    lines.append(f"{net} {sta} {location} {code} {start_iso} {end_iso}")
        if lines:
            batches.append({
                "stationIds": ids, "stationSelections": selected,
                "lines": lines, "body": "\n".join(lines) + "\n",
            })
    return batches


def _select_fdsn_get_fallback_stations(stations: list[dict[str, Any]], limit: int | None = None) -> list[dict[str, Any]]:
    """Bound redundant GET traffic while preferring the freshest SeedLink stations."""
    cap = max(2, min(8, int(limit or FDSN_GET_FALLBACK_STATIONS_PER_BATCH)))
    return sorted(
        stations,
        key=lambda row: (
            row.get("status") != "activo",
            float(row.get("latencySeconds") if row.get("latencySeconds") is not None else 999999),
            str(row.get("network", "")), str(row.get("station", "")),
        ),
    )[:cap]


def _fetch_fdsn_get_fallback(
    stations: list[dict[str, Any]], start_iso: str, end_iso: str,
    timeout: tuple[int, int] = (5, 22),
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Retry an empty/unsupported bulk request as exact per-station GET requests.

    The official FDSN service supports both GET and POST. Some gateways/proxies
    handle a small GET selection more reliably than a multi-line POST.
    """
    payloads: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for station in stations:
        network = str(station.get("network", "")).strip()
        station_code = str(station.get("station", "")).strip()
        if not network or not station_code:
            continue
        for group in _station_channel_groups(station):
            params = {
                "network": network, "station": station_code,
                "location": group["location"] or "--",
                "channel": ",".join(group["channels"]),
                "starttime": start_iso, "endtime": end_iso,
                "nodata": "204",
            }
            try:
                response = requests.get(
                    DATASELECT_URL, params=params, timeout=timeout,
                    headers={"User-Agent": "SismoAnalisisChile/monitor"},
                )
                if response.status_code == 204 or not response.content:
                    continue
                if response.status_code >= 400:
                    errors.append({
                        "station": f"{network}.{station_code}",
                        "message": f"GET FDSN HTTP {response.status_code}: {(response.text or '')[:140]}",
                    })
                    continue
                payloads.append({
                    "raw": response.content, "httpStatus": response.status_code,
                    "station": f"{network}.{station_code}", "source": "GET individual",
                })
            except requests.RequestException as exc:
                errors.append({"station": f"{network}.{station_code}", "message": f"GET FDSN: {str(exc)[:150]}"})
    return payloads, errors


def _parse_fdsn_availability(text: str) -> list[dict[str, str]]:
    """Parse FDSN availability text rows without assuming a fixed header language."""
    spans: list[dict[str, str]] = []
    date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$")
    for raw_line in (text or "").splitlines():
        line = raw_line.strip().lstrip("#").strip()
        if not line:
            continue
        fields = [part.strip() for part in line.split("|")] if "|" in line else line.split()
        dates = [part for part in fields if date_pattern.match(part)]
        if len(dates) < 2:
            continue
        spans.append({
            "network": fields[0] if len(fields) > 0 else "",
            "station": fields[1] if len(fields) > 1 else "",
            "location": fields[2] if len(fields) > 2 else "",
            "channel": fields[3] if len(fields) > 3 else "",
            "start": dates[-2], "end": dates[-1],
        })
    return spans


def _query_fdsn_availability(
    stations: list[dict[str, Any]], start_iso: str, end_iso: str,
    timeout: tuple[int, int] = (5, 18), max_requests: int = 24,
) -> dict[str, Any]:
    """Query CSN Availability through bounded, explicit GET selections.

    The previous implementation sent a multiline POST selection file. The live
    CSN endpoint returned HTTP 400 ``Request contains no selections`` despite
    DataSelect succeeding. The FDSN specification explicitly supports GET; one
    request per station/location group avoids the server-side POST selection
    parser and makes each failed selection identifiable.
    """
    if not stations:
        return {"ok": False, "httpStatus": None, "spanCount": 0,
                "error": "No hay estaciones para consultar disponibilidad.",
                "queriedSelections": 0, "emptySelections": 0}
    spans: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    queried = 0
    empty = 0
    http_statuses: list[int] = []
    cap = max(1, min(48, int(max_requests)))
    for station in stations:
        network = str(station.get("network", "")).strip()
        station_code = str(station.get("station", "")).strip()
        if not network or not station_code:
            continue
        groups = _station_channel_groups(station)
        for group in groups:
            if queried >= cap:
                break
            channels = [str(code).strip().upper() for code in group.get("channels", [])
                        if len(str(code).strip()) == 3 and str(code).strip().isalnum()]
            if not channels:
                continue
            params = {
                "network": network,
                "station": station_code,
                "location": group.get("location") or "--",
                "channel": ",".join(sorted(set(channels))),
                "starttime": start_iso,
                "endtime": end_iso,
                "format": "text",
                "nodata": "204",
            }
            queried += 1
            selection_id = f"{network}.{station_code}.{params['location']}.{params['channel']}"
            try:
                response = requests.get(
                    AVAILABILITY_URL, params=params, timeout=timeout,
                    headers={"User-Agent": "SismoAnalisisChile/monitor"},
                )
                http_statuses.append(int(response.status_code))
                if response.status_code == 204 or not response.content:
                    empty += 1
                    continue
                if response.status_code >= 400:
                    errors.append({
                        "selection": selection_id,
                        "message": f"Availability GET HTTP {response.status_code}: {(response.text or '')[:180]}",
                    })
                    continue
                parsed = _parse_fdsn_availability(response.text)
                if parsed:
                    spans.extend(parsed)
                else:
                    # A successful but empty text body is a valid no-coverage
                    # response; preserve that distinction from an HTTP error.
                    empty += 1
            except requests.RequestException as exc:
                errors.append({"selection": selection_id, "message": f"Availability GET: {str(exc)[:180]}"})
        if queried >= cap:
            break

    latest = max((row["end"] for row in spans), default=None)
    ok = queried > 0 and not errors
    http_status = 200 if spans else (204 if queried and not errors else (http_statuses[-1] if http_statuses else None))
    if spans:
        message = f"Availability encontró {len(spans)} segmentos en {queried} consultas GET."
    elif errors:
        message = f"Availability no pudo completar {len(errors)} de {queried} consultas GET."
    elif queried:
        message = f"Availability respondió correctamente: 0 segmentos en {queried} selecciones válidas."
    else:
        message = "No se construyeron selecciones de canal válidas para Availability."
    return {
        "ok": ok, "httpStatus": http_status, "spanCount": len(spans),
        "latestEndUTC": latest, "spans": spans[:30],
        "queriedSelections": queried, "emptySelections": empty,
        "errors": errors[:20], "message": message,
    }


def _next_fdsn_adaptive_delay(current_delay: int, configured_delay: int,
                               has_data: bool, success_streak: int = 0) -> int:
    """Adjust the archive lag when DataSelect has an independent storage delay.

    The CSN SeedLink monitor reflects the live feed, whereas FDSN DataSelect
    serves records from the waveform archive. Those paths can have different
    latencies. Empty DataSelect windows therefore increase the lag gradually;
    stable successful cycles cautiously move it back toward the configured floor.
    """
    floor = max(30, int(configured_delay))
    current = max(floor, int(current_delay))
    if not has_data:
        return min(FDSN_MAX_ADAPTIVE_DELAY_SECONDS,
                   current + FDSN_ADAPTIVE_DELAY_STEP_SECONDS)
    if success_streak >= 5 and current > floor:
        return max(floor, current - 15)
    return current


class _AutomaticMonitorWorker:
    """One session-scoped acquisition worker. Tries SeedLink, then FDSN polling fallback."""
    def __init__(self, out_queue: queue.Queue, min_stations: int = 6, max_stations: int = MAX_EVENT_STATIONS,
                 settings: dict[str, Any] | None = None):
        self.out_queue = out_queue
        self.min_stations = max(2, min(20, int(min_stations)))
        self.max_stations = max(self.min_stations, min(MAX_EVENT_STATIONS, int(max_stations)))
        self.settings = normalize_monitor_settings(settings)
        self.excluded_stations = set(self.settings["excludedStations"])
        self.region = dict(self.settings["region"])
        self.stop_event = threading.Event()
        self.client = None
        self.thread: threading.Thread | None = None
        self.stations: list[dict[str, Any]] = []
        self.station_map: dict[tuple[str, str], dict[str, Any]] = {}
        self.trace_debug_station_keys: set[tuple[str, str]] = set()
        self.buffers: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.buffer_lock = threading.RLock()
        self.magnitude_active: set[str] = set()
        self.magnitude_pending: dict[str, dict[str, Any]] = {}
        self.magnitude_lock = threading.Lock()
        self.mww_retry_timers: dict[str, threading.Timer] = {}
        self.mww_retry_lock = threading.Lock()
        self.magnitude_retry_timers: dict[str, threading.Timer] = {}
        self.magnitude_retry_counts: dict[str, int] = {}
        self.magnitude_retry_lock = threading.Lock()
        self.last_pick_eval: dict[tuple[str, str, str, str], float] = {}
        self.last_trace_emit: dict[tuple[str, str, str, str], float] = {}
        self.pick_signatures: set[str] = set()
        # Horizontal arrivals can be processed before the vertical P trace from
        # the same station. Keep a small pending queue instead of discarding a
        # possible S pick merely because of packet/channel arrival ordering.
        self.pending_s_candidates: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.pending_s_lock = threading.RLock()
        self._warned_processing_keys: set[tuple[str, str, str, str]] = set()
        self.response_inventory_cache: dict[tuple[str, str], Any] = {}
        self.response_inventory_cache_expiry: dict[tuple[str, str], float] = {}
        self.response_inventory_lock = threading.RLock()
        self.associator = _AutoNetworkAssociator(
            self.emit, self.min_stations, self.max_stations,
            magnitude_callback=self._start_event_magnitude,
            association_window_seconds=self.settings["associationWindowSeconds"],
            maximum_rms_seconds=self.settings["maximumRmsSeconds"],
            maximum_gap_degrees=self.settings["maximumAzimuthalGapDegrees"],
            magnitude_switch_threshold=self.settings["magnitudeSwitchThreshold"],
            minimum_candidate_ratio=self.settings["minimumCandidateRatio"],
        )
        self.mode = ""
        # Live acquisition and detector observability. These counters distinguish
        # "no earthquake detected" from "no waveform is reaching the detector".
        self.trace_packets_received = 0
        self.unmapped_trace_packets = 0
        self.detected_pick_count = 0
        self.detector_evaluations = 0
        self.detector_candidates = 0
        self.processing_errors = 0
        self.last_processing_error = ""
        self.last_packet_utc = ""
        self.last_unmapped_trace = ""
        self.active_station_last_seen: dict[tuple[str, str], float] = {}
        self.last_telemetry_emit = 0.0
        self.last_seedlink_trace_monotonic: float | None = None

    def emit(self, payload: dict[str, Any]):
        try:
            self.out_queue.put_nowait(payload)
        except queue.Full:
            try:
                self.out_queue.get_nowait()
                self.out_queue.put_nowait(payload)
            except Exception:
                pass

    def stop(self):
        self.stop_event.set()
        with self.mww_retry_lock:
            for timer in self.mww_retry_timers.values():
                try:
                    timer.cancel()
                except Exception:
                    pass
            self.mww_retry_timers.clear()
        with self.magnitude_retry_lock:
            for timer in self.magnitude_retry_timers.values():
                try:
                    timer.cancel()
                except Exception:
                    pass
            self.magnitude_retry_timers.clear()
            self.magnitude_retry_counts.clear()
        try:
            conn = getattr(self.client, "conn", None)
            if conn is not None:
                # Tell ObsPy's collect loop to terminate, then interrupt a
                # blocking socket read so it can observe the termination flag.
                try:
                    conn.terminate()
                except Exception:
                    pass
                sock = getattr(conn, "socket", None)
                if sock:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    try:
                        sock.close()
                    except Exception:
                        pass
        except Exception:
            pass

    def run(self):
        self.emit({"type": "status", "status": "discovering", "message": "Iniciando monitor. El mapa ya está disponible; consultando inventario compacto del CSN…"})
        try:
            discovery_limit = self.settings["maxSeedLinkStations"] if self.settings["seedlinkEnabled"] else self.settings["maxFdsnStations"]
            self.stations, meta = discover_live_stations(
                progress=lambda message: self.emit({"type": "status", "status": "discovering", "message": message}),
                region=self.region, station_limit=discovery_limit,
                excluded_stations=list(self.excluded_stations),
            )
        except Exception as exc:
            if not self.stop_event.is_set():
                self.emit({"type": "error", "message": f"No se pudo descubrir la red del CSN: {str(exc)[:250]}"})
            return
        if self.stop_event.is_set():
            return
        if len(self.stations) < 2:
            self.emit({"type": "error", "message": "Se necesitan al menos dos estaciones con canales verticales y horizontales en la región configurada."})
            return
        station_payload = [{
            "network": s["network"], "station": s["station"],
            "latitude": s["latitude"], "longitude": s["longitude"],
            "elevation": s["elevation"], "channels": s["channels"],
            "selector": s["selector"], "status": s["status"],
            "latencySeconds": s["latencySeconds"],
        } for s in self.stations]
        self.station_map = {(s["network"], s["station"]): s for s in self.stations}
        trace_stations = _even_station_sample(self.stations, min(8, len(self.stations)))
        self.trace_debug_station_keys = {(s["network"], s["station"]) for s in trace_stations}
        # The calculation maximum is automatic: use every station discovered for this session,
        # capped only by the server resource ceiling. It is not a user-selected station count.
        self.max_stations = max(self.min_stations, min(MAX_EVENT_STATIONS, len(self.stations)))
        self.associator.max_stations = self.max_stations
        self.emit({"type": "stations", "stations": station_payload, "meta": {**meta, "automaticEventStationMaximum": self.max_stations}})

        if self.settings["seedlinkEnabled"]:
            try:
                self._run_seedlink()
                return
            except Exception as exc:
                if self.stop_event.is_set():
                    return
                self.emit({"type": "status", "status": "fallback", "message": (
                    f"No se pudo abrir SeedLink externo en {SEEDLINK_HOST}:{SEEDLINK_PORT} ({str(exc)[:140]}). "
                    "Se activa el respaldo automático FDSN DataSelect; no es un flujo continuo."
                )})
        try:
            self._run_fdsn_fallback()
        except Exception as exc:
            if not self.stop_event.is_set():
                self.emit({"type": "error", "message": (
                    "El respaldo FDSN no pudo iniciar o continuar: "
                    f"{exc.__class__.__name__}: {str(exc)[:220]}"
                )})

    def _close_seedlink_connection(self):
        """Interrupt a blocked SeedLink read without stopping the FDSN fallback."""
        try:
            conn = getattr(self.client, "conn", None)
            if conn is not None:
                try:
                    conn.terminate()
                except Exception:
                    pass
                sock = getattr(conn, "socket", None)
                if sock:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    try:
                        sock.close()
                    except Exception:
                        pass
        except Exception:
            pass

    def _run_seedlink(self):
        if self.stop_event.is_set():
            return
        from obspy.clients.seedlink.easyseedlink import create_client
        server = f"{SEEDLINK_HOST}:{SEEDLINK_PORT}"
        # Bound the initial TCP probe. If the public feed endpoint is not
        # externally reachable, the session moves to FDSN instead of hanging.
        try:
            with socket.create_connection((SEEDLINK_HOST, SEEDLINK_PORT), timeout=3.5):
                pass
        except OSError as exc:
            raise RuntimeError(f"No hay acceso TCP al endpoint candidato: {exc}") from exc
        client = create_client(
            server,
            on_data=self._on_trace,
            on_seedlink_error=self._on_seedlink_error,
            on_terminate=self._on_seedlink_terminate,
        )
        self.client = client
        sock = getattr(getattr(client, "conn", None), "socket", None)
        if sock is not None:
            sock.settimeout(6)
        try:
            capabilities = list(client.capabilities)
        except Exception as exc:
            self._close_seedlink_connection()
            raise RuntimeError(f"El servidor no entregó capacidades SeedLink compatibles: {exc}") from exc
        if "multistation" not in {str(item).lower() for item in capabilities}:
            self._close_seedlink_connection()
            raise RuntimeError("El servidor SeedLink no anuncia capacidad multistation.")

        selected_stations = 0
        selected_streams = 0
        failures: list[str] = []
        for index, station in enumerate(self.stations, start=1):
            if self.stop_event.is_set():
                break
            station_selected = 0
            # Subscribe to exact channels from the inventory. This also handles
            # mixed-band stations (e.g. HHZ + BHN/BHE); the internal selector
            # label "MIX" is not a legal SeedLink selector and must never be sent.
            for code in _seedlink_selectors(station):
                try:
                    client.select_stream(station["network"], station["station"], code)
                    station_selected += 1
                    selected_streams += 1
                except Exception as exc:
                    failures.append(f"{station['network']}.{station['station']}.{code}: {str(exc)[:70]}")
            if station_selected:
                selected_stations += 1
            if index % 8 == 0:
                self.emit({"type": "status", "status": "subscribing",
                           "message": f"Suscribiendo canales SeedLink: {selected_stations}/{index} estaciones · {selected_streams} canales…"})
        if selected_stations < 2 or selected_streams < 4:
            self._close_seedlink_connection()
            raise RuntimeError(
                f"SeedLink aceptó solo {selected_streams} canales de {selected_stations} estaciones; se requieren al menos dos estaciones y cuatro canales."
            )
        if sock is not None:
            sock.settimeout(None)
        self.mode = "seedlink"
        self.last_seedlink_trace_monotonic = None
        self.emit({"type": "status", "status": "streaming", "mode": "seedlink",
                   "message": f"Suscripciones aceptadas: {selected_stations} estaciones y {selected_streams} canales. Verificando recepción real de paquetes…",
                   "server": server, "capabilities": capabilities,
                   "subscriptionFailures": failures[:10]})

        # Do not trust a successful TCP handshake or subscription as proof of
        # live data. Run the blocking client in a daemon thread and watchdog the
        # first packet and subsequent gaps. A silent/misconfigured feed falls
        # back automatically to the working HTTP waveform path.
        run_error: list[BaseException] = []

        def run_client():
            try:
                client.run()
            except BaseException as exc:  # propagated to the watchdog below
                run_error.append(exc)

        client_thread = threading.Thread(target=run_client, name="sismo-seedlink-receiver", daemon=True)
        client_thread.start()
        started = time.monotonic()
        no_data_timeout = max(8.0, float(os.getenv("SEEDLINK_NO_DATA_TIMEOUT_SECONDS", "12")))
        while not self.stop_event.is_set():
            if run_error:
                raise RuntimeError(f"El receptor SeedLink terminó con error: {str(run_error[0])[:160]}")
            if not client_thread.is_alive():
                if self.stop_event.is_set():
                    break
                raise RuntimeError("El receptor SeedLink terminó sin mantener el flujo de datos.")
            now_mono = time.monotonic()
            last_packet = self.last_seedlink_trace_monotonic
            reference = last_packet if last_packet is not None else started
            if now_mono - reference > no_data_timeout:
                elapsed = now_mono - started
                self._close_seedlink_connection()
                client_thread.join(timeout=2.0)
                if last_packet is None:
                    raise RuntimeError(
                        f"SeedLink aceptó las suscripciones, pero no entregó ninguna traza en {elapsed:.0f} s. Se activa FDSN."
                    )
                raise RuntimeError(
                    f"SeedLink dejó de entregar trazas durante {no_data_timeout:.0f} s. Se activa FDSN."
                )
            self.stop_event.wait(1.0)
        self._close_seedlink_connection()
        client_thread.join(timeout=2.0)

    def _on_seedlink_error(self):
        # ObsPy EasySeedLinkClient invokes this callback without arguments.
        self.emit({"type": "status", "status": "seedlink_error", "message": "El servidor SeedLink devolvió un paquete de error; se mantiene la escucha."})

    def _on_seedlink_terminate(self):
        if not self.stop_event.is_set():
            self.emit({"type": "status", "status": "seedlink_closed", "message": "El servidor SeedLink cerró la conexión."})

    def _on_trace(self, trace):
        self.last_seedlink_trace_monotonic = time.monotonic()
        try:
            self._process_trace(trace)
        except Exception as exc:
            self.processing_errors += 1
            self.last_processing_error = f"No se pudo procesar una traza: {str(exc)[:180]}"
            self.emit({"type": "status", "status": "processing_warning", "message": self.last_processing_error})

    def _start_event_magnitude(self, event: dict[str, Any]):
        """Queue the latest event revision; cancel a scheduled retry if a new revision arrives."""
        event_id = str(event.get("id", ""))
        if not event_id:
            return
        with self.magnitude_retry_lock:
            timer = self.magnitude_retry_timers.pop(event_id, None)
        if timer:
            timer.cancel()
        snapshot = json.loads(json.dumps(event))
        with self.magnitude_lock:
            if event_id in self.magnitude_active:
                self.magnitude_pending[event_id] = snapshot
                return
            self.magnitude_active.add(event_id)
        threading.Thread(
            target=self._magnitude_worker,
            args=(event_id, snapshot),
            name="sismo-event-magnitude", daemon=True,
        ).start()

    def _schedule_magnitude_retry(self, event: dict[str, Any], magnitude: dict[str, Any]):
        """Retry once more after later S windows/StationXML become available; cap to two retries."""
        event_id = str(event.get("id", ""))
        if not event_id or self.stop_event.is_set():
            return
        if magnitude.get("preferred") or any(
            isinstance(magnitude.get(key), dict) and magnitude[key].get("value") is not None
            for key in ("ML", "Mw", "Mww")
        ):
            return
        if magnitude.get("status") not in {"insufficient_data", "error", "partial"}:
            return
        with self.magnitude_retry_lock:
            attempt = self.magnitude_retry_counts.get(event_id, 0)
            if attempt >= 2 or event_id in self.magnitude_retry_timers:
                return
            attempt += 1
            self.magnitude_retry_counts[event_id] = attempt
            timer = threading.Timer(45.0, self._retry_event_magnitude, args=(event_id, attempt))
            timer.daemon = True
            self.magnitude_retry_timers[event_id] = timer
            timer.start()
        self.emit({
            "type": "magnitude_retry", "eventId": event_id, "attempt": attempt,
            "message": f"La magnitud aún no tiene datos suficientes. Se repetirá la evaluación automáticamente ({attempt}/2) cuando lleguen más muestras.",
        })

    def _retry_event_magnitude(self, event_id: str, attempt: int):
        with self.magnitude_retry_lock:
            self.magnitude_retry_timers.pop(event_id, None)
        if self.stop_event.is_set():
            return
        latest = None
        with self.associator._lock:
            for stored in self.associator.events:
                if str(stored.get("id")) == event_id:
                    latest = json.loads(json.dumps(stored))
                    break
        if latest is None:
            return
        latest["magnitudeRetryAttempt"] = attempt
        self._start_event_magnitude(latest)

    def _magnitude_worker(self, event_id: str, event: dict[str, Any]):
        current = event
        try:
            # Do not wait for the last predicted S wave across the whole country:
            # that can postpone even a P-window ML estimate for several minutes.
            # The first pass waits only for the latest observed P window (+8 s).
            # Missing S-window samples are skipped and the existing bounded retry
            # mechanism re-evaluates the event as more waveform arrives.
            try:
                p_window_ends = [
                    parse_utc(pick["time"]).timestamp() + 8.0
                    for pick in current.get("picks", [])
                    if str(pick.get("phase", "")).upper() == "P" and pick.get("time")
                ]
                latest_p_end = max(p_window_ends) if p_window_ends else time.time()
                wait_seconds = max(0.0, min(8.0, latest_p_end - time.time()))
            except Exception:
                wait_seconds = 2.0
            if self.stop_event.wait(wait_seconds):
                return
            while not self.stop_event.is_set():
                magnitude_result = self._calculate_event_magnitude(current)
                with self.magnitude_lock:
                    pending = self.magnitude_pending.pop(event_id, None)
                    if pending is not None:
                        current = pending
                        continue
                    self.magnitude_active.discard(event_id)
                if magnitude_result:
                    self._schedule_magnitude_retry(current, magnitude_result)
                return
        finally:
            with self.magnitude_lock:
                self.magnitude_active.discard(event_id)
                self.magnitude_pending.pop(event_id, None)

    def _cancel_mww_retry(self, event_id: str):
        with self.mww_retry_lock:
            timer = self.mww_retry_timers.pop(event_id, None)
        if timer:
            try:
                timer.cancel()
            except Exception:
                pass

    def _schedule_mww_retry(self, event: dict[str, Any], magnitude: dict[str, Any], attempt: int = 1):
        """Recheck the CSN W-phase catalogue every five minutes after origin.

        The CSN describes iterative W-phase solutions after the initial origin;
        retries are capped so they cannot accumulate indefinitely on free hosting.
        """
        if self.stop_event.is_set() or attempt > 5:
            return
        event_id = str(event.get("id", ""))
        if not event_id:
            return
        snapshot = json.loads(json.dumps(event))
        mag_snapshot = json.loads(json.dumps(magnitude))
        timer = threading.Timer(300.0, self._retry_mww_catalog, args=(snapshot, mag_snapshot, attempt))
        timer.daemon = True
        with self.mww_retry_lock:
            old = self.mww_retry_timers.pop(event_id, None)
            if old:
                old.cancel()
            self.mww_retry_timers[event_id] = timer
        timer.start()

    def _retry_mww_catalog(self, event: dict[str, Any], magnitude: dict[str, Any], attempt: int):
        event_id = str(event.get("id", ""))
        with self.mww_retry_lock:
            self.mww_retry_timers.pop(event_id, None)
        if self.stop_event.is_set():
            return
        solution = event.get("solution") or {}
        try:
            result = lookup_csn_mww(
                str(solution["originTime"]), float(solution["latitude"]), float(solution["longitude"])
            )
        except Exception as exc:
            result = {"value": None, "type": "Mww", "status": "source_unavailable",
                      "message": f"Consulta W-phase fallida: {str(exc)[:160]}",
                      "source": "Centro Sismológico Nacional",
                      "sourceUrl": "https://www.csn.uchile.cl/focalmechanism/"}
        updated = json.loads(json.dumps(magnitude))
        updated["Mww"] = result
        if result.get("value") is not None:
            updated.update({
                "preferred": "Mww", "branch": "wphase", "status": "complete",
                "message": "Mww publicada por el CSN mediante inversión de fase W. Sustituye la estimación provisional anterior como magnitud preferida.",
            })
        else:
            updated["mwwRetryCount"] = attempt
            updated["message"] = (
                "Mww todavía no aparece en el catálogo W-phase del CSN. "
                "Se conserva Mw Brune como estimación experimental cuando es admisible; para eventos grandes no se fuerza una magnitud preferida."
            )
        with self.associator._lock:
            for stored in self.associator.events:
                if stored.get("id") == event_id:
                    stored["magnitude"] = updated
                    break
        self.emit({"type": "magnitude", "eventId": event_id, "magnitude": updated})
        if result.get("value") is None and attempt < 5 and float((updated.get("ML") or {}).get("value") or 0) >= self.settings["magnitudeSwitchThreshold"]:
            self._schedule_mww_retry(event, updated, attempt + 1)

    def _calculate_event_magnitude(self, event: dict[str, Any]):
        """Estimate ML/Mw from recent response-corrected buffers, retaining station diagnostics."""
        event_id = event["id"]
        try:
            from obspy import Trace, read_inventory, UTCDateTime
            from obspy.geodetics import gps2dist_azimuth
            from obspy.taup import TauPyModel
            from magnitude import wood_anderson_measurement

            solution = event.get("solution") or {}
            event_lat = float(solution["latitude"])
            event_lon = float(solution["longitude"])
            depth_km = float(solution.get("depthKm", 10.0))
            origin_epoch = parse_utc(solution.get("originTime", "")).timestamp()
            taup_for_s_windows = TauPyModel("iasp91")
            picks_by_station: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
            for pick in event.get("picks", []):
                station_key = (str(pick.get("network", "")), str(pick.get("station", "")))
                phase = str(pick.get("phase", "")).upper()
                if phase in {"P", "S"}:
                    current = picks_by_station.setdefault(station_key, {})
                    if phase not in current or float(pick.get("score", 0) or 0) > float(current[phase].get("score", 0) or 0):
                        current[phase] = pick

            # Snapshot the traces at the event origin. Keep both horizontal
            # components; local magnitude is measured on horizontal Wood-Anderson
            # seismograms, while vertical traces are retained for diagnostics only.
            station_snapshots: dict[tuple[str, str], list[tuple[tuple[str, str, str, str], dict[str, Any]]]] = {}
            with self.buffer_lock:
                for station_key in picks_by_station:
                    items = []
                    for key, buf in self.buffers.items():
                        component = key[3][-1:].upper()
                        if key[0:2] != station_key or component not in {"Z", "N", "E", "1", "2"}:
                            continue
                        items.append((key, {"data": np.asarray(buf["data"], dtype=np.float64).copy(),
                                            "start": buf["start"], "sr": float(buf["sr"])}))
                    station_snapshots[station_key] = items

            ml_rows: list[dict[str, Any]] = []
            brune_candidates: list[dict[str, Any]] = []
            brune_rows: list[dict[str, Any]] = []
            station_results: list[dict[str, Any]] = []
            missing_channels: dict[tuple[str, str], list[tuple[str, str, str, str]]] = {}
            event_times: list[float] = []
            for phases in picks_by_station.values():
                for row in phases.values():
                    if row.get("time"):
                        event_times.append(parse_utc(row["time"]).timestamp())

            # Reuse instrument responses during a monitor session. Response
            # epochs are stable compared with event processing; every trace is
            # still selected by channel and event time before deconvolution.
            now_epoch = time.time()
            response_inventories: dict[tuple[str, str], Any] = {}
            cache_misses: dict[tuple[str, str], list[tuple[str, str, str, str]]] = {}
            with self.response_inventory_lock:
                for station_key, snapshots in station_snapshots.items():
                    cached = self.response_inventory_cache.get(station_key)
                    expiry = self.response_inventory_cache_expiry.get(station_key, 0)
                    if cached is not None and expiry > now_epoch:
                        response_inventories[station_key] = cached
                    else:
                        cache_misses[station_key] = [key for key, _ in snapshots]

            # The CSN Station service documents HTTP-GET for StationXML. Query
            # each participating station once with wildcard channel/location so
            # mixed-band channels and empty location codes are not lost by a
            # comma-separated cross-product. Requests run concurrently.
            station_xml_errors: dict[tuple[str, str], str] = {}
            if cache_misses:
                start_ts = min(event_times) - 60.0 if event_times else now_epoch - 60.0
                end_ts = max(event_times) + 300.0 if event_times else now_epoch + 120.0
                start_iso = datetime.fromtimestamp(start_ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                end_iso = datetime.fromtimestamp(end_ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

                def fetch_station_response(station_key):
                    params = {
                        "format": "xml", "level": "response",
                        "network": station_key[0], "station": station_key[1],
                        "location": "*", "channel": "*",
                        "starttime": start_iso, "endtime": end_iso,
                        "includerestricted": "false",
                    }
                    response = HTTP.get(STATION_URL, params=params, timeout=(5, 24))
                    if response.status_code == 204 or not response.content:
                        raise RuntimeError("El servicio FDSN Station no devolvió StationXML para el intervalo del evento.")
                    if response.status_code >= 400:
                        raise RuntimeError(f"FDSN Station HTTP {response.status_code}: {response.text[:160]}")
                    inventory = read_inventory(io.BytesIO(response.content), format="STATIONXML")
                    has_response = any(
                        channel.response is not None
                        for network in inventory for station in network for channel in station
                    )
                    if not has_response:
                        raise RuntimeError("El StationXML recibido no contiene respuestas instrumentales.")
                    return station_key, inventory

                with ThreadPoolExecutor(max_workers=min(12, max(1, len(cache_misses)))) as pool:
                    future_map = {pool.submit(fetch_station_response, key): key for key in cache_misses}
                    for future in as_completed(future_map):
                        station_key = future_map[future]
                        try:
                            station_key, station_inventory = future.result(timeout=28)
                            with self.response_inventory_lock:
                                self.response_inventory_cache[station_key] = station_inventory
                                self.response_inventory_cache_expiry[station_key] = time.time() + 6 * 3600
                            response_inventories[station_key] = station_inventory
                        except Exception as exc:
                            station_xml_errors[station_key] = str(exc)[:220]

            for station_key, phases in picks_by_station.items():
                if self.stop_event.is_set():
                    break
                meta = self.station_map.get(station_key)
                if not meta:
                    station_results.append({"network": station_key[0], "station": station_key[1],
                                            "status": "station_metadata_missing", "channelsAvailable": 0,
                                            "message": "La estación no está presente en el inventario de esta sesión."})
                    continue
                snapshots = station_snapshots.get(station_key, [])
                if not snapshots:
                    station_results.append({"network": station_key[0], "station": station_key[1],
                                            "status": "no_waveform_buffer", "channelsAvailable": 0,
                                            "message": "No hay señales recientes conservadas para esta estación."})
                    continue
                if "P" not in phases:
                    station_results.append({"network": station_key[0], "station": station_key[1],
                                            "status": "no_p_pick", "channelsAvailable": len(snapshots),
                                            "message": "No hay llegada P asociada."})
                    continue
                station_inventory = response_inventories.get(station_key)
                if station_inventory is None:
                    station_results.append({"network": station_key[0], "station": station_key[1],
                                            "status": "response_metadata_unavailable", "channelsAvailable": len(snapshots),
                                            "stationXMLRequest": station_xml_errors.get(station_key, "No existe inventario en caché y no se obtuvo StationXML."),
                                            "message": "No se obtuvo StationXML con respuesta instrumental para esta estación. " + station_xml_errors.get(station_key, "Revisa disponibilidad y época de los canales.")})
                    continue

                p_time = parse_utc(phases["P"]["time"]).timestamp()
                observed_s_time = parse_utc(phases["S"]["time"]).timestamp() if "S" in phases else None

                predicted_s_time = None
                predicted_s_error = None
                if observed_s_time is None:
                    predicted_s_time = _predict_s_arrival_epoch(
                        taup_for_s_windows, origin_epoch, depth_km, event_lat, event_lon,
                        float(meta["latitude"]), float(meta["longitude"]),
                    )
                    if predicted_s_time is None:
                        predicted_s_error = "TauP no entregó una llegada S para esta distancia."
                s_time = observed_s_time if observed_s_time is not None else predicted_s_time
                s_time_source = "observed" if observed_s_time is not None else ("predicted_iasp91" if predicted_s_time is not None else "unavailable")
                phase_windows = [(p_time - 1.0, p_time + 8.0)]
                if s_time is not None:
                    phase_windows.append((s_time - 1.0, s_time + 16.0))

                distance_m, _, _ = gps2dist_azimuth(
                    event_lat, event_lon, float(meta["latitude"]), float(meta["longitude"])
                )
                epicentral_km = float(distance_m) / 1000.0
                hypocentral_km = math.hypot(epicentral_km, depth_km)
                station_ml_amplitudes: list[dict[str, Any]] = []
                station_brune_candidates = []
                response_ok = 0
                velocity_corrected = 0
                displacement_corrected = 0
                response_failures: list[dict[str, str]] = []
                component_amplitudes: list[dict[str, Any]] = []
                horizontal_count = 0
                vertical_count = 0

                for key, buf in snapshots:
                    sr = float(buf["sr"])
                    component = key[3][-1:].upper()
                    if component == "Z":
                        vertical_count += 1
                    else:
                        horizontal_count += 1
                    if sr < 10 or len(buf["data"]) < int(sr * 12):
                        response_failures.append({"channel": key[3], "reason": "Registro demasiado corto o frecuencia inferior a 10 Hz para Wood–Anderson."})
                        continue
                    raw_trace = Trace(data=buf["data"], header={
                        "network": key[0], "station": key[1], "location": key[2],
                        "channel": key[3], "sampling_rate": sr, "starttime": buf["start"],
                    })
                    nyquist = sr / 2.0
                    f1 = max(0.005, min(0.04, nyquist * 0.006))
                    f2 = max(f1 * 1.5, min(0.12, nyquist * 0.025))
                    f3 = min(12.0, nyquist * 0.72)
                    f4 = min(18.0, nyquist * 0.9)
                    if not (f1 < f2 < f3 < f4 < nyquist):
                        response_failures.append({"channel": key[3], "reason": "Nyquist insuficiente para deconvolución estable."})
                        continue
                    try:
                        channel_inventory = station_inventory.select(
                            network=key[0], station=key[1], location=key[2] or "", channel=key[3],
                            time=UTCDateTime(p_time),
                        )
                        if not channel_inventory or not any(
                            channel.response is not None for net in channel_inventory for sta in net for channel in sta
                        ):
                            raise RuntimeError("No existe respuesta instrumental para el canal/época de la señal.")
                    except Exception as exc:
                        response_failures.append({"channel": key[3], "reason": str(exc)[:180]})
                        continue

                    # IMPORTANT: use two separately response-corrected copies.
                    # Canonical Wood-Anderson simulation receives ground velocity
                    # (m/s) and uses the one-zero PAZ in magnitude.py. Brune's
                    # displacement spectrum instead requires ground displacement
                    # (m). Combining these outputs was a unit/transfer-function bug
                    # that could suppress or bias every local-magnitude result.
                    tr_vel = None
                    tr_disp = None
                    wa_error = None
                    disp_error = None
                    for output, target_name in (("VEL", "velocity"), ("DISP", "displacement")):
                        corrected = raw_trace.copy()
                        try:
                            corrected.detrend("demean")
                            corrected.detrend("linear")
                            corrected.taper(max_percentage=0.04, type="cosine")
                            corrected.remove_response(
                                inventory=channel_inventory, output=output,
                                pre_filt=(f1, f2, f3, f4), water_level=60,
                                zero_mean=False, taper=False,
                            )
                            values = np.asarray(corrected.data, dtype=np.float64)
                            if values.size < int(sr * 8) or not np.all(np.isfinite(values)):
                                raise RuntimeError(f"La traza corregida a {target_name} no contiene muestras suficientes o finitas.")
                            if output == "VEL":
                                tr_vel = corrected
                            else:
                                tr_disp = corrected
                        except Exception as exc:
                            if output == "VEL":
                                wa_error = str(exc)[:180]
                            else:
                                disp_error = str(exc)[:180]
                    if tr_vel is not None:
                        velocity_corrected += 1
                    if tr_disp is not None:
                        displacement_corrected += 1
                    if tr_vel is not None or tr_disp is not None:
                        response_ok += 1
                    else:
                        response_failures.append({"channel": key[3], "reason": f"Falló la corrección VEL y DISP. VEL: {wa_error}; DISP: {disp_error}"[:220]})
                        continue

                    # Standard local magnitude is measured on horizontal components
                    # after response removal to velocity, then Wood-Anderson simulation.
                    if component in {"N", "E", "1", "2"}:
                        if tr_vel is not None:
                            wa = wood_anderson_measurement(tr_vel, phase_windows)
                            if wa.get("amplitudeMm") is not None:
                                station_ml_amplitudes.append({
                                    "amplitudeMm": float(wa["amplitudeMm"]), "channel": key[3],
                                    "windowAmplitudes": wa.get("windowAmplitudes", []),
                                    "measurement": wa.get("measurement"),
                                })
                                component_amplitudes.append({"channel": key[3], "amplitudeMm": round(float(wa["amplitudeMm"]), 6)})
                            else:
                                response_failures.append({"channel": key[3], "reason": wa.get("message", "No se obtuvo amplitud Wood–Anderson.")})
                        else:
                            response_failures.append({"channel": key[3], "reason": f"No se pudo corregir a velocidad para Wood–Anderson: {wa_error or 'sin detalle'}"[:220]})

                    # The Brune spectral fit must use a separate response-corrected
                    # displacement trace. Never pass Wood-Anderson or velocity data.
                    if component in {"N", "E", "1", "2"} and s_time is not None:
                        if tr_disp is not None:
                            station_brune_candidates.append({
                                "trace": tr_disp.copy(),
                                "signalWindow": (s_time + 0.25, s_time + 12.25),
                                "noiseWindow": (p_time - 18.0, p_time - 2.0),
                                "distanceKm": hypocentral_km,
                                "network": station_key[0], "station": station_key[1],
                            })
                        else:
                            response_failures.append({"channel": key[3], "reason": f"No se pudo corregir a desplazamiento para espectro Brune: {disp_error or 'sin detalle'}"[:220]})

                if station_ml_amplitudes:
                    # One maximum horizontal P/S amplitude per station, as described by CSN.
                    strongest = max(station_ml_amplitudes, key=lambda row: row["amplitudeMm"])
                    ml_rows.append({
                        "network": station_key[0], "station": station_key[1],
                        "amplitudeMm": strongest["amplitudeMm"],
                        "epicentralDistanceKm": epicentral_km,
                        "hypocentralDistanceKm": hypocentral_km,
                        "component": strongest["channel"],
                        "componentAmplitudes": component_amplitudes,
                    })
                brune_candidates.extend(station_brune_candidates)
                station_results.append({
                    "network": station_key[0], "station": station_key[1],
                    "status": "amplitude_ok" if station_ml_amplitudes else ("response_ok_no_horizontal_amplitude" if response_ok else "no_response_corrected_channels"),
                    "channelsAvailable": len(snapshots),
                    "horizontalChannelsAvailable": horizontal_count,
                    "verticalChannelsAvailable": vertical_count,
                    "channelsResponseCorrected": response_ok,
                    "channelsVelocityCorrected": velocity_corrected,
                    "channelsDisplacementCorrected": displacement_corrected,
                    "woodAndersonHorizontalAmplitudes": len(station_ml_amplitudes),
                    "bruneCandidates": len(station_brune_candidates),
                    "sArrivalSource": s_time_source,
                    "predictedSArrivalUTC": (datetime.fromtimestamp(s_time, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z") if s_time is not None else None),
                    "predictedSMessage": predicted_s_error,
                    "responseFailures": response_failures[:10],
                    "epicentralDistanceKm": round(epicentral_km, 1),
                    "hypocentralDistanceKm": round(hypocentral_km, 1),
                    "message": ("Amplitud Wood–Anderson horizontal medida." if station_ml_amplitudes
                                else ("Sin componente horizontal con respuesta válida." if response_ok == 0
                                      else "Respuesta corregida, pero no se obtuvo una ventana P/S horizontal con muestras suficientes.")),
                })

            ml = estimate_ml(ml_rows, minimum_stations=2)
            mww = lookup_csn_mww(str(solution.get("originTime", "")), event_lat, event_lon)
            magnitude: dict[str, Any] = {
                "status": "complete" if ml.get("value") is not None or mww.get("value") is not None else "insufficient_data",
                "threshold": self.settings["magnitudeSwitchThreshold"],
                "ML": ml, "Mw": None, "Mww": mww, "preferred": None,
                "stationDetails": station_results,
                "stationsWithInstrumentResponse": sum(1 for row in station_results if row.get("channelsResponseCorrected", 0) > 0),
                "stationsWithWoodAndersonAmplitude": ml.get("stationsUsed", 0),
                "branch": "unresolved",
                "thresholdMeaning": f"{self.settings['magnitudeSwitchThreshold']:.1f} es el umbral operativo configurable; no es un umbral establecido por el artículo del CSN.",
                "diagnostics": {
                    "eventStations": len(picks_by_station),
                    "stationsWithWaveformBuffers": sum(1 for row in station_results if row.get("channelsAvailable", 0) > 0),
                    "responseCorrectedChannels": sum(int(row.get("channelsResponseCorrected", 0)) for row in station_results),
                    "velocityCorrectedChannels": sum(int(row.get("channelsVelocityCorrected", 0)) for row in station_results),
                    "displacementCorrectedChannels": sum(int(row.get("channelsDisplacementCorrected", 0)) for row in station_results),
                    "stationMagnitudeRows": len(ml_rows),
                    "stationsWithBothPhases": sum(1 for phases in picks_by_station.values() if "P" in phases and "S" in phases),
                    "stationXmlRequests": len(cache_misses),
                    "stationXmlFailures": len(station_xml_errors),
                    "stationXmlFailureDetails": [
                        {"network": key[0], "station": key[1], "reason": reason}
                        for key, reason in station_xml_errors.items()
                    ][:20],
                    "responseInventoryCacheHits": len(response_inventories) - len(cache_misses),
                    "message": "ML usa trazas corregidas a velocidad (VEL) antes de simular Wood–Anderson; Mw Brune usa una copia independiente corregida a desplazamiento (DISP). El motor registra por estación/canal ambos estados y los motivos de descarte; las cuentas instrumentales nunca se convierten directamente en magnitud.",
                },
            }

            def calculate_brune_fallback():
                """Run spectral Mw once, grouping multiple components by station."""
                brune_by_station: dict[tuple[str, str], list[dict[str, Any]]] = {}
                for candidate in brune_candidates:
                    if self.stop_event.is_set():
                        break
                    fit = estimate_brune_mw(
                        candidate["trace"], signal_window=candidate["signalWindow"],
                        noise_window=candidate["noiseWindow"], distance_km=candidate["distanceKm"],
                    )
                    if fit:
                        key = (candidate["network"], candidate["station"])
                        brune_by_station.setdefault(key, []).append(fit)
                rows = []
                for station_key, fits in brune_by_station.items():
                    best = min(fits, key=lambda row: row["spectralLogRms"])
                    rows.append({**best, "network": station_key[0], "station": station_key[1]})
                for detail in station_results:
                    detail["bruneFits"] = len(brune_by_station.get((detail["network"], detail["station"]), []))
                magnitude["diagnostics"]["stationsWithBruneSpectrum"] = len(rows)
                result = aggregate_brune_results(rows, minimum_stations=2)
                magnitude["Mw"] = result
                return result

            if mww.get("value") is not None:
                self._cancel_mww_retry(event_id)
                magnitude.update({
                    "branch": "wphase", "preferred": "Mww", "status": "complete",
                    "message": "Mww publicada por el CSN mediante inversión de fase W. Es una referencia externa, no una inversión W ejecutada por esta aplicación.",
                })
            elif ml.get("value") is None and brune_candidates:
                # Do not let an unavailable ML calculation suppress a usable
                # two-station spectral Mw attempt. Brune is a separate observable
                # and can succeed when WA phases or the <600 km ML subset are absent.
                mw = calculate_brune_fallback()
                if mw.get("value") is not None:
                    magnitude.update({
                        "branch": "moment_fallback", "preferred": "Mw",
                        "status": "preliminary_low_confidence" if mw.get("stationsUsed", 0) == 2 else "experimental",
                        "message": "ML no pudo obtener dos amplitudes válidas; se conserva Mw Brune como estimación espectral independiente. Resultado experimental y de baja confianza con dos estaciones.",
                    })
                else:
                    diagnostic_counts = magnitude["diagnostics"]
                    magnitude.update({
                        "status": "insufficient_data", "preferred": None,
                        "message": (ml.get("message") or "No hay al menos dos estaciones con amplitudes Wood–Anderson horizontales válidas.") +
                                    f" Se asociaron {diagnostic_counts['eventStations']} estaciones; "
                                    f"{diagnostic_counts['stationsWithWaveformBuffers']} conservan trazas, "
                                    f"{diagnostic_counts['responseCorrectedChannels']} canales corrigieron respuesta y "
                                    f"{diagnostic_counts.get('stationsWithBruneSpectrum', 0)} estaciones aportaron espectros Brune. "
                                    "Revisa el diagnóstico individual de estación/canal.",
                    })
            elif ml.get("value") is None:
                diagnostic_counts = magnitude["diagnostics"]
                magnitude.update({
                    "status": "insufficient_data",
                    "preferred": None,
                    "message": (ml.get("message") or "No hay al menos dos estaciones con amplitudes Wood–Anderson horizontales válidas.") +
                                f" Se asociaron {diagnostic_counts['eventStations']} estaciones; "
                                f"{diagnostic_counts['stationsWithWaveformBuffers']} conservan trazas y "
                                f"{diagnostic_counts['responseCorrectedChannels']} canales corrigieron respuesta. "
                                "Revisa el diagnóstico individual de estación/canal.",
                })
            elif select_magnitude_branch(float(ml["value"]), self.settings["magnitudeSwitchThreshold"]) == "ML":
                magnitude.update({
                    "branch": "local", "preferred": "ML",
                    "status": "preliminary_low_confidence" if ml.get("stationsUsed", 0) == 2 else "complete",
                    "message": f"ML preliminar calculada con {ml.get('stationsUsed', 0)} estaciones. Dos estaciones producen una estimación de baja confianza; la corrección de atenuación requiere calibración regional chilena.",
                    "thresholdCaution": abs(float(ml["value"]) - self.settings["magnitudeSwitchThreshold"]) <= 0.2,
                })
            else:
                mw = calculate_brune_fallback()
                preliminary_ml = float(ml["value"])
                preferred_after_brune = select_preferred_magnitude(preliminary_ml, mw.get("value"), mww.get("value"),
                                                                   threshold=self.settings["magnitudeSwitchThreshold"])
                if preferred_after_brune == "Mw":
                    magnitude.update({
                        "branch": "moment", "preferred": "Mw",
                        "status": "complete" if mw.get("stationsUsed", 0) >= 3 else "preliminary_low_confidence",
                        "message": "Mw espectral Brune experimental. Con dos estaciones se marca como preliminar de baja confianza; no es Mww.",
                        "thresholdCaution": 0 <= preliminary_ml - self.settings["magnitudeSwitchThreshold"] <= 0.2,
                    })
                elif mw.get("value") is not None and preliminary_ml >= 6.5:
                    magnitude.update({
                        "branch": "large_event_waiting_wphase", "preferred": None, "status": "partial",
                        "message": "Mw Brune se conserva como diagnóstico; para eventos grandes se requiere Mww/W-phase o una inversión de tensor validada.",
                    })
                else:
                    magnitude.update({
                        "branch": "moment_pending", "preferred": None, "status": "partial",
                        "message": "ML superó el umbral operativo, pero aún no hay suficientes espectros S con SNR para Mw Brune ni Mww coincidente.",
                    })
                if preliminary_ml >= self.settings["magnitudeSwitchThreshold"] and mww.get("status") in {"not_found", "source_unavailable", "detail_unavailable"}:
                    self._schedule_mww_retry(event, magnitude, attempt=1)

            with self.associator._lock:
                for stored in self.associator.events:
                    if stored.get("id") == event_id:
                        stored["magnitude"] = magnitude
                        break
            self.emit({"type": "magnitude", "eventId": event_id, "magnitude": magnitude})
            return magnitude
        except Exception as exc:
            magnitude = {
                "status": "error", "ML": None, "Mw": None, "Mww": None, "preferred": None,
                "message": f"Error en cálculo de magnitud: {str(exc)[:220]}",
                "warning": "No se generó una magnitud. Revisa el detalle de error y la respuesta instrumental de las estaciones.",
            }
            self.emit({"type": "magnitude", "eventId": event_id, "magnitude": magnitude})
            return magnitude

    def _emit_telemetry_if_due(self, last_data_utc: str | None = None):
        now = time.time()
        if now - self.last_telemetry_emit < 10.0:
            return
        self.last_telemetry_emit = now
        active_stations = sum(1 for seen in self.active_station_last_seen.values() if now - seen <= 120.0)
        recent_candidates = sum(1 for row in self.associator.events if row.get("status") == "network_candidate")
        with self.pending_s_lock:
            pending_s_count = sum(len(rows) for rows in self.pending_s_candidates.values())
        self.emit({
            "type": "telemetry", "mode": self.mode,
            "tracePackets": self.trace_packets_received,
            "pendingSPhaseCandidates": pending_s_count,
            "unmappedTracePackets": self.unmapped_trace_packets,
            "activeStations": active_stations,
            "detectorEvaluations": self.detector_evaluations,
            "detectorCandidates": self.detector_candidates,
            "processingErrors": self.processing_errors,
            "lastProcessingError": self.last_processing_error,
            "lastUnmappedTrace": self.last_unmapped_trace,
            "detectedPicks": self.detected_pick_count,
            "networkCandidates": recent_candidates,
            "lastDataUTC": last_data_utc or self.last_packet_utc or None,
            "utc": iso_utc(datetime.now(timezone.utc)),
        })

    def _has_observed_p_before_s(self, network: str, station: str, s_epoch: float) -> bool:
        """Accept a horizontal S candidate only after a P pick at the same station.

        Horizontal components can also trigger on the first P arrival. Requiring
        a preceding vertical P pick prevents that same onset being mislabeled S.
        The P pick is still a candidate, not an analyst-confirmed phase.
        """
        with self.associator._lock:
            rows = list(self.associator.picks)
        for row in rows:
            if row.get("phase") != "P" or (row.get("network"), row.get("station")) != (network, station):
                continue
            try:
                delta = float(s_epoch) - parse_utc(row["time"]).timestamp()
            except Exception:
                continue
            if 1.0 <= delta <= 240.0:
                return True
        return False

    def _publish_detected_pick(self, pick: dict[str, Any]) -> bool:
        """Publish one unique, unconfirmed phase pick to the network associator."""
        when = parse_utc(pick["time"]).timestamp()
        signature = f"{pick['network']}.{pick['station']}.{pick['phase']}.{round(when / 3)}"
        if signature in self.pick_signatures:
            return False
        if len(self.pick_signatures) > 5000:
            self.pick_signatures.clear()
        self.pick_signatures.add(signature)
        self.detected_pick_count += 1
        self.emit({"type": "pick", "pick": pick})
        self.associator.add(pick)
        return True

    def _queue_pending_s_candidate(self, pick: dict[str, Any]) -> None:
        """Retain a horizontal onset until a matching preceding P pick is known."""
        key = (str(pick["network"]), str(pick["station"]))
        epoch = parse_utc(pick["time"]).timestamp()
        with self.pending_s_lock:
            rows = [row for row in self.pending_s_candidates.get(key, [])
                    if epoch - parse_utc(row["time"]).timestamp() <= 300.0
                    and abs(epoch - parse_utc(row["time"]).timestamp()) > 5.0]
            rows.append(pick)
            self.pending_s_candidates[key] = rows[-8:]

    def _flush_pending_s_candidates(self, network: str, station: str, p_epoch: float) -> int:
        """Release pending horizontal picks only when they follow P plausibly."""
        key = (str(network), str(station))
        ready: list[dict[str, Any]] = []
        with self.pending_s_lock:
            rows = self.pending_s_candidates.get(key, [])
            for row in rows:
                s_epoch = parse_utc(row["time"]).timestamp()
                delta = s_epoch - p_epoch
                if 1.0 <= delta <= 240.0:
                    ready.append(row)
                # Pending entries are consumed on the first P evaluation for
                # that station. Onsets at/before P are likely P energy/noise;
                # onsets more than 240 s after P are outside the accepted S-P gate.
            self.pending_s_candidates.pop(key, None)
        published = 0
        for row in ready:
            if self._publish_detected_pick(row):
                published += 1
        return published

    def _handle_s_phase_candidate(self, pick: dict[str, Any]) -> bool:
        """Accept S after a known P, or hold it until channel ordering is resolved."""
        network, station = pick["network"], pick["station"]
        s_epoch = parse_utc(pick["time"]).timestamp()
        with self.associator._lock:
            station_picks = [row for row in self.associator.picks
                             if row.get("phase") == "P"
                             and (row.get("network"), row.get("station")) == (network, station)]
        if station_picks:
            if self._has_observed_p_before_s(network, station, s_epoch):
                return self._publish_detected_pick(pick)
            # A P is already known, but this onset is at/before P or outside
            # the accepted S-P window. It is not kept as a pending S.
            return False
        self._queue_pending_s_candidate(pick)
        return False

    def _process_trace(self, trace):
        from obspy import Trace
        net = str(getattr(trace.stats, "network", ""))
        sta = str(getattr(trace.stats, "station", ""))
        loc = str(getattr(trace.stats, "location", ""))
        cha = str(getattr(trace.stats, "channel", ""))
        key = (net, sta, loc, cha)
        packet_end = iso_utc(trace.stats.endtime)
        self.trace_packets_received += 1
        self.last_packet_utc = packet_end
        meta = self.station_map.get((net, sta))
        if not meta:
            self.unmapped_trace_packets += 1
            self.last_unmapped_trace = f"{net}.{sta}.{loc}.{cha} não existe no inventário usado nesta sessão"
            if self.unmapped_trace_packets == 1:
                self.emit({"type": "status", "status": "processing_warning", "message": f"Pacote recebido de {net}.{sta}.{loc}.{cha}, mas a estação não coincide com o inventário. Verifica códigos de rede/estación."})
            self._emit_telemetry_if_due(packet_end)
            return
        if not len(trace.data):
            self.processing_errors += 1
            self.last_processing_error = f"Traza vacía: {net}.{sta}.{loc}.{cha}"
            self._emit_telemetry_if_due(packet_end)
            return
        sr = float(trace.stats.sampling_rate)
        # Keep a short rolling archive in float32. The detector copies only its
        # newest 90 seconds; magnitude calculations can inspect the five-minute window.
        data = np.asarray(trace.data, dtype=np.float32)
        start_ts = _time_epoch(trace.stats.starttime)
        with self.buffer_lock:
            self.buffers[key] = merge_waveform_buffer(
                self.buffers.get(key), data, start_ts, trace.stats.starttime, sr,
                max_history_seconds=300.0,
            )
            current = self.buffers[key]
            buffered = current["data"]
            # The full 5-minute buffer remains available for magnitude work, but
            # the continuous detector only copies/filters the newest 90 seconds.
            analysis_limit = max(int(sr * 90.0), int(sr * 10.0))
            analysis_count = min(len(buffered), analysis_limit)
            offset_samples = len(buffered) - analysis_count
            current_data = np.asarray(buffered[offset_samples:], dtype=np.float64).copy()
            analysis_start_epoch = _time_epoch(current["start"]) + (offset_samples / sr)
            try:
                from obspy import UTCDateTime
                current_start = UTCDateTime(analysis_start_epoch)
            except Exception:
                current_start = datetime.fromtimestamp(analysis_start_epoch, timezone.utc)
        now = time.time()
        self.active_station_last_seen[(net, sta)] = now
        comp = cha[-1:].upper()
        if len(current_data) >= int(sr * 10) and now - self.last_pick_eval.get(key, 0) >= 4:
            self.last_pick_eval[key] = now
            if comp in {"Z", "N", "E", "1", "2"}:
                try:
                    analysis_trace = Trace(data=current_data.copy(), header={
                        "network": net, "station": sta, "location": loc, "channel": cha,
                        "sampling_rate": sr, "starttime": current_start,
                    })
                    analysis_trace.detrend("demean")
                    analysis_trace.detrend("linear")
                    high = min(float(self.settings["filterHighHz"]), sr * 0.42)
                    low = min(float(self.settings["filterLowHz"]), high * 0.65)
                    if high > low:
                        analysis_trace.filter("bandpass", freqmin=low, freqmax=high, corners=3, zerophase=True)
                    phase = "P" if comp == "Z" else "S"
                    self.detector_evaluations += 1
                    candidate = detect_recent_candidate(
                        analysis_trace, phase, recent_seconds=(85.0 if phase == "S" else 80.0),
                        sta_seconds=self.settings["staSeconds"], lta_seconds=self.settings["ltaSeconds"],
                        trigger_on=self.settings["triggerOn"], trigger_off=self.settings["triggerOff"],
                    )
                    if candidate and float(candidate.get("candidateRatio", 0)) >= self.settings["minimumCandidateRatio"]:
                        self.detector_candidates += 1
                        pick = {
                            **candidate, "network": net, "station": sta,
                            "latitude": meta["latitude"], "longitude": meta["longitude"],
                            "elevation": meta.get("elevation", 0), "confirmed": False,
                        }
                        if phase == "S":
                            # SeedLink/FDSN channels are not guaranteed to be
                            # processed in Z-before-horizontal order. Hold this
                            # candidate briefly if P is not in the associator yet.
                            self._handle_s_phase_candidate(pick)
                        elif self._publish_detected_pick(pick):
                            self._flush_pending_s_candidates(net, sta, parse_utc(pick["time"]).timestamp())
                except Exception as exc:
                    # Do not silently swallow a failed detection pass. Throttle
                    # messages per channel but retain total counters for diagnosis.
                    self.processing_errors += 1
                    self.last_processing_error = f"Detector {net}.{sta}.{cha}: {str(exc)[:180]}"
                    if key not in self._warned_processing_keys:
                        self._warned_processing_keys.add(key)
                        self.emit({
                            "type": "status", "status": "processing_warning",
                            "message": self.last_processing_error,
                        })

        if ((net, sta) in self.trace_debug_station_keys and now - self.last_trace_emit.get(key, 0) >= 15):
            self.last_trace_emit[key] = now
            plot_count = min(len(current_data), max(int(sr * 45.0), 1))
            plot_offset = len(current_data) - plot_count
            plot_data = current_data[plot_offset:]
            plot_start = current_start + (plot_offset / sr)
            samples = downsample(plot_data, max_points=180)
            peak = float(np.nanmax(np.abs(plot_data))) if len(plot_data) else 0.0
            filtered_samples = []
            ratio_samples = []
            ratio_peak = 0.0
            try:
                from obspy.signal.trigger import classic_sta_lta
                plot_trace = Trace(data=plot_data.copy(), header={
                    "network": net, "station": sta, "location": loc, "channel": cha,
                    "sampling_rate": sr, "starttime": plot_start,
                })
                plot_trace.detrend("demean")
                plot_trace.detrend("linear")
                high = min(float(self.settings["filterHighHz"]), sr * 0.42)
                low = min(float(self.settings["filterLowHz"]), high * 0.65)
                if high > low:
                    plot_trace.filter("bandpass", freqmin=low, freqmax=high, corners=3, zerophase=True)
                filtered_samples = downsample(plot_trace.data, max_points=220)
                if sr >= 2 and len(plot_trace.data) > int(sr * self.settings["ltaSeconds"]) + 2:
                    cft = classic_sta_lta(
                        np.nan_to_num(np.asarray(plot_trace.data, dtype=np.float64)),
                        max(1, int(self.settings["staSeconds"] * sr)),
                        max(2, int(self.settings["ltaSeconds"] * sr)),
                    )
                    ratio_samples = downsample(np.clip(cft, 0, 20), max_points=160)
                    ratio_peak = float(np.nanmax(cft[-max(1, int(sr * 30)):]))
            except Exception:
                pass
            self.emit({"type": "trace", "network": net, "station": sta, "channel": cha,
                       "start": iso_utc(plot_start), "end": iso_utc(trace.stats.endtime),
                       "sampleRate": sr, "samples": samples, "filteredSamples": filtered_samples,
                       "ratioSamples": ratio_samples, "ratioPeak": ratio_peak,
                       "triggerOn": self.settings["triggerOn"], "triggerOff": self.settings["triggerOff"],
                       "peak": peak, "lat": meta["latitude"], "lon": meta["longitude"]})

        # A low-rate heartbeat distinguishes stalled acquisition from data that
        # reaches the detector but produces no phases or network association.
        self._emit_telemetry_if_due(packet_end)

    def _run_fdsn_fallback(self):
        # SeedLink status is a useful station-priority hint, not proof that its
        # waveform archive is populated. Keep a fallback pool when live metadata
        # is insufficient, but always report which path actually delivered data.
        live_stations = [row for row in self.stations if row.get("status") == "activo"]
        source_stations = live_stations if len(live_stations) >= 2 else self.stations
        stations = _even_station_sample(source_stations, self.settings["maxFdsnStations"])
        if len(stations) < 2:
            self.emit({"type": "error", "message": "El respaldo FDSN necesita al menos dos estaciones con canales verticales y horizontales."})
            return
        self.mode = "fdsn_poll"
        configured_delay = max(30, int(self.settings["fdsnDelaySeconds"]))
        effective_delay = max(30, configured_delay)
        success_streak = 0
        empty_cycles_since_availability = 0
        last_availability: dict[str, Any] | None = None
        self.emit({"type": "status", "status": "streaming", "mode": "fdsn_poll",
                   "message": (f"Respaldo FDSN automático: {len(stations)} estaciones; POST por lotes con GET individual alternativo, "
                               f"ventanas de {self.settings['fdsnWindowSeconds']} s cada "
                               f"{self.settings['fdsnPollIntervalSeconds']} s. "
                               f"Retardo inicial del archivo: {effective_delay} s. "
                               "La recepción solo se considera operativa cuando llegan muestras MiniSEED."),
                   "server": "CSN FDSN DataSelect"})
        from obspy import read, UTCDateTime

        def parse_payload(payload: dict[str, Any], start_iso: str, end_iso: str):
            stream = read(io.BytesIO(payload["raw"]), format="MSEED")
            stream.trim(starttime=UTCDateTime(start_iso), endtime=UTCDateTime(end_iso),
                        pad=False, nearest_sample=False)
            return [trace for trace in stream
                    if getattr(trace.stats, "npts", len(getattr(trace, "data", []))) > 0
                    and np.asarray(getattr(trace, "data", [])).size > 0]

        while not self.stop_event.is_set():
            cycle_start = time.monotonic()
            end_dt = datetime.now(timezone.utc).timestamp() - effective_delay
            start_dt = end_dt - self.settings["fdsnWindowSeconds"]
            start_iso = datetime.fromtimestamp(start_dt, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            end_iso = datetime.fromtimestamp(end_dt, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            batches = _build_fdsn_bulk_batches(stations, start_iso, end_iso, stations_per_batch=8)
            trace_count = 0
            station_data: set[str] = set()
            successful_batches = 0
            empty_batches = 0
            empty_batch_details: list[dict[str, Any]] = []
            batch_errors: list[dict[str, Any]] = []
            source_trace_counts: dict[str, int] = {"POST por lotes": 0, "GET individual": 0}

            def fetch_batch(batch: dict[str, Any]):
                payloads: list[dict[str, Any]] = []
                local_errors: list[dict[str, str]] = []
                http_status: int | None = None
                post_error: str | None = None
                try:
                    response = requests.post(
                        DATASELECT_URL, data=batch["body"],
                        headers={"Content-Type": "text/plain", "User-Agent": "SismoAnalisisChile/monitor"},
                        timeout=(5, 42),
                    )
                    http_status = response.status_code
                    if response.status_code < 400 and response.content:
                        payloads.append({"raw": response.content, "httpStatus": response.status_code,
                                         "station": ",".join(batch.get("stationIds", [])), "source": "POST por lotes"})
                    elif response.status_code >= 400:
                        post_error = f"POST FDSN HTTP {response.status_code}: {(response.text or '')[:150]}"
                except requests.RequestException as exc:
                    post_error = f"POST FDSN: {str(exc)[:150]}"
                # Do not rely on a single transport shape. The CSN service supports
                # both FDSN GET and POST; retry empty/failed batch requests as exact
                # station + location + channel queries.
                if not payloads:
                    fallback_stations = _select_fdsn_get_fallback_stations(batch.get("stationSelections", []))
                    fallback, fallback_errors = _fetch_fdsn_get_fallback(
                        fallback_stations, start_iso, end_iso, timeout=(5, 22)
                    )
                    payloads.extend(fallback)
                    local_errors.extend(fallback_errors)
                if post_error:
                    local_errors.append({"station": ",".join(batch.get("stationIds", [])), "message": post_error})
                return batch, payloads, http_status, local_errors

            if not batches:
                self.emit({"type": "cycle", "status": "error", "completedAtUTC": iso_utc(datetime.now(timezone.utc)),
                           "message": "No se generaron solicitudes FDSN: el inventario no contiene canales SEED de tres caracteres."})
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(batches))) as pool:
                    futures = {pool.submit(fetch_batch, batch): batch for batch in batches}
                    for future in as_completed(futures):
                        if self.stop_event.is_set():
                            break
                        batch = futures[future]
                        try:
                            _, payloads, http_status, local_errors = future.result()
                            batch_errors.extend({"stations": [row.get("station", "")], "message": row.get("message", "")}
                                                for row in local_errors if row.get("message"))
                            batch_trace_count = 0
                            parse_failures: list[str] = []
                            for payload in payloads:
                                try:
                                    valid_traces = parse_payload(payload, start_iso, end_iso)
                                    for trace in valid_traces:
                                        if self.stop_event.is_set():
                                            break
                                        self._process_trace(trace)
                                        trace_count += 1
                                        batch_trace_count += 1
                                        source_name = str(payload.get("source", "POST por lotes"))
                                        source_trace_counts[source_name] = source_trace_counts.get(source_name, 0) + 1
                                        station_data.add(f"{trace.stats.network}.{trace.stats.station}")
                                except Exception as exc:
                                    parse_failures.append(f"{payload.get('source', 'MiniSEED')}: {str(exc)[:150]}")
                            # A 200 response can still be an HTML/text gateway body
                            # or a MiniSEED window with no usable records. In that
                            # case try the alternate GET path once before declaring
                            # the batch empty.
                            if batch_trace_count == 0 and payloads and not self.stop_event.is_set():
                                fallback_stations = _select_fdsn_get_fallback_stations(batch.get("stationSelections", []))
                                fallback, fallback_errors = _fetch_fdsn_get_fallback(
                                    fallback_stations, start_iso, end_iso, timeout=(5, 22)
                                )
                                for item in fallback:
                                    try:
                                        for trace in parse_payload(item, start_iso, end_iso):
                                            if self.stop_event.is_set():
                                                break
                                            self._process_trace(trace)
                                            trace_count += 1
                                            batch_trace_count += 1
                                            source_name = str(item.get("source", "GET individual"))
                                            source_trace_counts[source_name] = source_trace_counts.get(source_name, 0) + 1
                                            station_data.add(f"{trace.stats.network}.{trace.stats.station}")
                                    except Exception as exc:
                                        parse_failures.append(f"{item.get('source', 'GET')}: {str(exc)[:150]}")
                                batch_errors.extend({"stations": [row.get("station", "")], "message": row.get("message", "")}
                                                    for row in fallback_errors if row.get("message"))
                            if batch_trace_count:
                                successful_batches += 1
                            else:
                                empty_batches += 1
                                if len(empty_batch_details) < 8:
                                    empty_batch_details.append({
                                        "stations": batch.get("stationIds", [])[:8],
                                        "postHttpStatus": http_status,
                                        "getAttempts": sum(len(_station_channel_groups(row)) for row in _select_fdsn_get_fallback_stations(batch.get("stationSelections", []))),
                                        "reason": "; ".join(parse_failures[:2]) or "POST y GET no devolvieron muestras MiniSEED",
                                    })
                        except Exception as exc:
                            batch_errors.append({
                                "stations": batch.get("stationIds", [])[:8],
                                "message": f"Error de adquisición FDSN: {str(exc)[:200]}",
                            })

                if self.stop_event.is_set():
                    break
                next_delay = effective_delay
                availability_diagnostic = None
                if trace_count:
                    status = "partial" if batch_errors else "ok"
                    message = (f"{trace_count} trazas MiniSEED recibidas desde {len(station_data)} estaciones "
                               f"({successful_batches}/{len(batches)} lotes con muestras; retardo {effective_delay} s; "
                               f"POST {source_trace_counts.get('POST por lotes', 0)} / GET {source_trace_counts.get('GET individual', 0)} trazas).")
                    if batch_errors:
                        message += f" {len(batch_errors)} intentos alternativos fallaron; se conservaron los datos recibidos."
                    success_streak += 1
                    empty_cycles_since_availability = 0
                    next_delay = _next_fdsn_adaptive_delay(
                        effective_delay, configured_delay, has_data=True, success_streak=success_streak
                    )
                    if next_delay < effective_delay:
                        success_streak = 0
                        message += f" Se reduce gradualmente el retardo a {next_delay} s."
                elif batch_errors:
                    status = "error"
                    success_streak = 0
                    empty_cycles_since_availability += 1
                    message = f"Ningún lote entregó trazas; {len(batch_errors)} errores de transporte/decodificación. Revisa el diagnóstico FDSN."
                else:
                    status = "sin_datos"
                    success_streak = 0
                    empty_cycles_since_availability += 1
                    next_delay = _next_fdsn_adaptive_delay(
                        effective_delay, configured_delay, has_data=False, success_streak=0
                    )
                    # Availability distinguishes an empty archive interval from
                    # a DataSelect request/response problem. Avoid probing it on
                    # every minute to keep the free service lightweight.
                    if empty_cycles_since_availability == 1 or empty_cycles_since_availability % 4 == 0:
                        avail_start = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                        avail_end = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                        last_availability = _query_fdsn_availability(stations[:8], avail_start, avail_end, timeout=(5, 18), max_requests=16)
                    availability_diagnostic = last_availability
                    if next_delay > effective_delay:
                        message = (f"DataSelect no entregó muestras en la ventana UTC (retardo {effective_delay} s; "
                                   f"{empty_batches}/{len(batches)} lotes vacíos). Se reintentará con {next_delay} s; "
                                   "esto no equivale a ausencia de actividad sísmica.")
                    else:
                        message = (f"DataSelect POST y GET no entregaron MiniSEED con un retardo de {effective_delay} s. "
                                   "La disponibilidad FDSN se consulta por separado; la falta de muestras no confirma ausencia de sismos.")
                    if availability_diagnostic:
                        if availability_diagnostic.get("spanCount", 0) > 0:
                            message += (f" Availability reporta {availability_diagnostic['spanCount']} segmentos en los últimos 30 min; "
                                        f"último extremo: {availability_diagnostic.get('latestEndUTC') or 'sin fecha'}.")
                        elif availability_diagnostic.get("ok"):
                            message += " Availability tampoco reporta segmentos en los últimos 30 min."
                        else:
                            message += f" Availability no pudo comprobarse: {availability_diagnostic.get('error', 'error desconocido')}."
                self.emit({
                    "type": "cycle", "status": status,
                    "completedAtUTC": iso_utc(datetime.now(timezone.utc)),
                    "traceCount": trace_count, "stationCount": len(stations),
                    "stationsWithData": len(station_data),
                    "successfulBatches": successful_batches, "totalBatches": len(batches),
                    "emptyBatches": empty_batches, "emptyBatchDetails": empty_batch_details,
                    "batchErrors": batch_errors[:12], "availability": availability_diagnostic,
                    "sourceTraceCounts": source_trace_counts,
                    "window": {"start": start_iso, "end": end_iso},
                    "archiveDelaySeconds": effective_delay,
                    "nextArchiveDelaySeconds": next_delay,
                    "message": message,
                })
                effective_delay = next_delay
            elapsed = time.monotonic() - cycle_start
            self.stop_event.wait(max(3.0, self.settings["fdsnPollIntervalSeconds"] - elapsed))


_monitor_lock = threading.Lock()
_monitor_worker: _AutomaticMonitorWorker | None = None


@app.get("/api/settings/defaults")
def settings_defaults():
    return normalize_monitor_settings({})


@app.get("/api/monitor/config")
def monitor_config():
    settings = normalize_monitor_settings({})
    return {
        "mode": "automatic-network-monitor",
        "discoveryCacheSeconds": DISCOVERY_CACHE_SECONDS,
        "seedlinkEnabled": settings["seedlinkEnabled"],
        "seedlinkHost": SEEDLINK_HOST,
        "seedlinkPort": SEEDLINK_PORT,
        "seedlinkPortIsStandardNotCSNConfirmed": True,
        "region": settings["region"],
        "maxSeedLinkStations": settings["maxSeedLinkStations"],
        "maxFdsnStations": settings["maxFdsnStations"],
        "defaultMinimumDetectionStations": 6,
        "minimumAllowedDetectionStations": 5,
        "maximumAllowedDetectionStations": 20,
        "minimumAssociationSupportRatio": 0.30,
        "pOriginWindowSeconds": 12.0,
        "maximumLocationStations": MAX_EVENT_STATIONS,
        "locationStationMaximumPolicy": "all detected event stations up to the server capacity; no user-selected cap",
        "fdsnPollIntervalSeconds": settings["fdsnPollIntervalSeconds"],
        "fdsnWindowSeconds": settings["fdsnWindowSeconds"],
        "detection": {key: settings[key] for key in ("filterLowHz", "filterHighHz", "staSeconds", "ltaSeconds", "triggerOn", "triggerOff", "minimumCandidateRatio")},
        "association": {key: settings[key] for key in ("associationWindowSeconds", "maximumRmsSeconds", "maximumAzimuthalGapDegrees")},
        "magnitudeSwitchThreshold": settings["magnitudeSwitchThreshold"],
    }


@app.websocket("/ws/monitor")
async def websocket_monitor(websocket: WebSocket):
    global _monitor_worker
    await websocket.accept()
    if not _monitor_lock.acquire(blocking=False):
        await websocket.send_json({"type": "error", "message": "Ya existe una sesión de monitoreo activa en este servicio. Cierra la otra pestaña e inténtalo de nuevo."})
        await websocket.close(code=1013)
        return
    try:
        min_stations = int(websocket.query_params.get("minStations", "6"))
        max_stations = int(websocket.query_params.get("maxStations", str(MAX_EVENT_STATIONS)))
    except ValueError:
        await websocket.send_json({"type": "error", "message": "Los límites de estaciones deben ser números enteros."})
        await websocket.close(code=1008)
        _monitor_lock.release()
        return
    if not (5 <= min_stations <= 20 and min_stations <= max_stations <= MAX_EVENT_STATIONS):
        await websocket.send_json({"type": "error", "message": f"Límites inválidos: mínimo 5–20 y máximo automático hasta {MAX_EVENT_STATIONS} estaciones."})
        await websocket.close(code=1008)
        _monitor_lock.release()
        return
    raw_settings: dict[str, Any] = {}
    try:
        region_keys = ("minlatitude", "maxlatitude", "minlongitude", "maxlongitude")
        raw_settings["region"] = {key: websocket.query_params.get(key, str(AUTO_REGION[key])) for key in region_keys}
        bool_value = websocket.query_params.get("seedlinkEnabled", "true").lower() not in {"0", "false", "no"}
        raw_settings["seedlinkEnabled"] = bool_value
        for key in ("maxSeedLinkStations", "maxFdsnStations", "fdsnPollIntervalSeconds", "fdsnWindowSeconds", "fdsnDelaySeconds", "associationWindowSeconds"):
            if websocket.query_params.get(key) is not None:
                raw_settings[key] = websocket.query_params.get(key)
        for key in ("filterLowHz", "filterHighHz", "staSeconds", "ltaSeconds", "triggerOn", "triggerOff", "minimumCandidateRatio", "maximumRmsSeconds", "maximumAzimuthalGapDegrees", "magnitudeSwitchThreshold"):
            if websocket.query_params.get(key) is not None:
                raw_settings[key] = websocket.query_params.get(key)
        excluded_raw = websocket.query_params.get("excludedStations", "")
        raw_settings["excludedStations"] = [item for item in excluded_raw.split(",") if item]
        monitor_settings = normalize_monitor_settings(raw_settings)
    except ValueError as exc:
        await websocket.send_json({"type": "error", "message": f"Configuración de monitor inválida: {str(exc)}"})
        await websocket.close(code=1008)
        _monitor_lock.release()
        return
    out_queue: queue.Queue = queue.Queue(maxsize=2500)
    worker = _AutomaticMonitorWorker(out_queue, min_stations=min_stations, max_stations=max_stations, settings=monitor_settings)
    _monitor_worker = worker
    thread = threading.Thread(target=worker.run, name="sismo-live-monitor", daemon=True)

    async def send_events():
        while True:
            try:
                payload = await asyncio.to_thread(out_queue.get, True, 0.6)
            except queue.Empty:
                continue
            await websocket.send_json(payload)

    sender = None
    try:
        # Send the handshake before starting the worker/sender task so only one
        # coroutine writes to the WebSocket at a time.
        await websocket.send_json({"type": "status", "status": "connected", "minimumStations": min_stations, "maximumStations": max_stations,
                                   "settings": monitor_settings,
                                   "message": f"Sesión conectada · localización desde {min_stations} hasta {max_stations} estaciones únicas."})
        thread.start()
        sender = asyncio.create_task(send_events())
        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=25)
            except asyncio.TimeoutError:
                continue
            try:
                message = json.loads(raw)
            except Exception:
                message = {}
            if message.get("type") == "stop":
                break
            if message.get("type") == "ping":
                try:
                    out_queue.put_nowait({"type": "pong", "utc": iso_utc(datetime.now(timezone.utc))})
                except queue.Full:
                    pass
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        worker.stop()
        try:
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
        except Exception:
            pass
        try:
            thread.join(timeout=3)
        except Exception:
            pass
        _monitor_worker = None
        _monitor_lock.release()
        try:
            await websocket.close()
        except Exception:
            pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8765, reload=False)
