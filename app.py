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
    return {
        "ok": True,
        "app": "SismoAnálisis Chile",
                "source": "CSN FDSN Web Services",
        "csnConnected": checks["station"]["ok"] and checks["dataselect"]["ok"],
        "services": checks,
        "station_service": STATION_URL,
        "dataselect_service": DATASELECT_URL,
        "availability_service": AVAILABILITY_URL,
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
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
    # Prefer the strongest onset in the recent interval; network association
    # then determines whether it is coherent with other stations.
    peak_ratio, when, refined = max(candidates, key=lambda item: item[1])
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
    """Try a preliminary solution from monitor candidates; never treat it as official."""
    if any(p.source != "auto" for p in payload.picks):
        raise HTTPException(400, "Este cálculo admite únicamente candidatos automáticos del monitor.")
    unique_stations = {(p.network, p.station) for p in payload.picks}
    p_count = sum(1 for p in payload.picks if p.phase.upper() == "P")
    s_count = sum(1 for p in payload.picks if p.phase.upper() == "S")
    required_p = 2 if len(unique_stations) == 2 else 3
    if len(unique_stations) < 2 or p_count < required_p or s_count < 1:
        raise HTTPException(400, "Se requieren fases P en las estaciones participantes y al menos una fase S compatible para asociación preliminar.")
    # Convert to internally accepted picks only for this experimental endpoint.
    # The source remains 'auto' and the response is explicitly marked unreviewed.
    internal_picks = []
    for pick in payload.picks:
        row = pick.model_dump() if hasattr(pick, "model_dump") else pick.dict()
        row["confirmed"] = True
        internal_picks.append(PickInput(**row))
    result = locate_solution(internal_picks, payload.model)
    result["automatic"] = True
    result["reviewStatus"] = "Candidato experimental no revisado"
    result["warning"] = (
        "Localización automática experimental a partir de picks STA/LTA + AIC no confirmados manualmente, "
        "con modelo global IASP91/AK135. No es una localización oficial, no debe usarse para alertas "
        "y requiere revisión sismológica independiente."
    )
    if result.get("depthConstrained") and result.get("usedStations", 0) == 2:
        result["eligibleForReview"] = bool(
            result.get("converged") and result.get("conditionNumber") is not None
            and result.get("conditionNumber") < 1e8 and result.get("rmsSeconds", 999) <= 3.5
        )
    else:
        result["eligibleForReview"] = bool(
            result.get("converged") and result.get("conditionNumber") is not None
            and result.get("conditionNumber") < 1e6 and not result.get("depthAtSearchBoundary")
            and result.get("usedStations", 0) >= 3 and result.get("rmsSeconds", 999) <= 2.5
            and result.get("azimuthalGapDeg", 360) <= 270
        )
    return result


def locate_solution(picks: list[PickInput], model_name: str):
    """Locate with 3+ stations freely, or 2 stations with a fixed trial depth.

    Two-station solutions require P at both stations and at least one S arrival.
    Depth is fixed to 10 km because this geometry cannot robustly resolve all
    four hypocentral unknowns. The result is low-confidence and intended only
    to support a preliminary epicentre/distance and magnitude attempt.
    """
    model_name = model_name.lower()
    if model_name not in {"iasp91", "ak135"}:
        raise HTTPException(400, "Modelo de velocidades no admitido. Usa iasp91 o ak135.")
    stations = []
    observations = []
    seen_arrivals = set()
    for p in picks:
        phase = p.phase.upper()
        if phase not in {"P", "S"}:
            raise HTTPException(400, f"Fase no válida para {p.network}.{p.station}: {p.phase}")
        if not p.confirmed:
            raise HTTPException(400, f"La llegada {phase} de {p.network}.{p.station} no está confirmada por el usuario.")
        arrival_key = (p.network, p.station, phase)
        if arrival_key in seen_arrivals:
            raise HTTPException(400, f"Hay más de una llegada {phase} para {p.network}.{p.station}; conserva una sola marca revisada.")
        seen_arrivals.add(arrival_key)
        if not (-90 <= p.latitude <= 90 and -180 <= p.longitude <= 180):
            raise HTTPException(400, f"Coordenadas inválidas para {p.network}.{p.station}.")
        obs = parse_utc(p.time).timestamp()
        stations.append((p.latitude, p.longitude, p.elevation / 1000.0, p.network, p.station))
        observations.append((obs, phase, p.latitude, p.longitude, p.elevation / 1000.0, p.network, p.station, p.source))

    unique = {(x[5], x[6]) for x in observations}
    two_station_mode = len(unique) == 2
    minimum_observations = 3 if two_station_mode else 4
    if len(unique) < 2 or len(observations) < minimum_observations:
        raise HTTPException(400, f"Se necesitan al menos {minimum_observations} llegadas P/S distribuidas en 2 o más estaciones.")
    station_phases: dict[tuple[str, str], set[str]] = {}
    for row in observations:
        station_phases.setdefault((row[5], row[6]), set()).add(row[1])
    if two_station_mode and (any("P" not in phases for phases in station_phases.values())
                             or not any("S" in phases for phases in station_phases.values())):
        raise HTTPException(400, "Con dos estaciones se requiere una fase P en ambas y al menos una fase S compatible.")

    try:
        from obspy.geodetics import gps2dist_azimuth, locations2degrees
        from obspy.taup import TauPyModel
        from scipy.optimize import least_squares
    except ImportError as exc:
        raise HTTPException(503, "Faltan dependencias de cálculo sismológico en el servidor. Revisa la compilación y las dependencias del despliegue.") from exc

    taup = TauPyModel(model=model_name)
    station_positions = {(s[3], s[4]): (s[0], s[1], s[2]) for s in stations}
    lat0 = float(np.mean([v[0] for v in station_positions.values()]))
    lon0 = float(np.mean([v[1] for v in station_positions.values()]))
    fixed_depth_km = 10.0 if two_station_mode else None
    depth0 = fixed_depth_km if two_station_mode else 30.0

    def travel(lat: float, lon: float, depth: float, stlat: float, stlon: float, phase: str):
        dist = locations2degrees(lat, lon, stlat, stlon)
        phases = ["P", "Pn", "Pg"] if phase == "P" else ["S", "Sn", "Sg"]
        try:
            arrs = taup.get_travel_times(source_depth_in_km=max(0.1, depth), distance_in_degree=dist, phase_list=phases)
            return min((float(a.time) for a in arrs), default=None)
        except Exception:
            return None

    origin_guesses = []
    for obs, phase, stlat, stlon, *_ in observations:
        tt = travel(lat0, lon0, depth0, stlat, stlon, phase)
        if tt is not None:
            origin_guesses.append(obs - tt)
    if not origin_guesses:
        raise HTTPException(422, "El modelo de velocidades no encontró fases teóricas compatibles con las llegadas seleccionadas.")
    t00 = float(np.median(origin_guesses))
    obs_min = min(o[0] for o in observations)

    st_lats = [v[0] for v in station_positions.values()]
    st_lons = [v[1] for v in station_positions.values()]
    lat_bounds = (max(-75.0, min(st_lats) - 8.0), min(-5.0, max(st_lats) + 8.0))
    lon_bounds = (max(-100.0, min(st_lons) - 10.0), min(-55.0, max(st_lons) + 10.0))
    if lat_bounds[0] >= lat_bounds[1] or lon_bounds[0] >= lon_bounds[1]:
        raise HTTPException(422, "La geometría de estaciones no permite definir límites de búsqueda.")

    origin_reference = obs_min
    origin_offset0 = t00 - origin_reference
    if two_station_mode:
        lower = [lat_bounds[0], lon_bounds[0], -1800.0]
        upper = [lat_bounds[1], lon_bounds[1], -0.01]
        x0 = [min(max(lat0, lower[0] + 0.01), upper[0] - 0.01),
              min(max(lon0, lower[1] + 0.01), upper[1] - 0.01),
              min(max(origin_offset0, lower[2] + 0.01), upper[2] - 0.01)]
        parameter_scales = np.asarray([1.0, 1.0, 30.0])

        def unpack(x):
            return float(x[0]), float(x[1]), float(fixed_depth_km), float(x[2])
    else:
        lower = [lat_bounds[0], lon_bounds[0], 0.1, -1800.0]
        upper = [lat_bounds[1], lon_bounds[1], 700.0, -0.01]
        x0 = [min(max(lat0, lower[0] + 0.01), upper[0] - 0.01),
              min(max(lon0, lower[1] + 0.01), upper[1] - 0.01),
              depth0, min(max(origin_offset0, lower[3] + 0.01), upper[3] - 0.01)]
        parameter_scales = np.asarray([1.0, 1.0, 40.0, 30.0])

        def unpack(x):
            return float(x[0]), float(x[1]), float(x[2]), float(x[3])

    def residuals(x):
        lat, lon, depth, origin_offset = unpack(x)
        origin = origin_reference + origin_offset
        res = []
        for obs, phase, stlat, stlon, *_ in observations:
            tt = travel(lat, lon, depth, stlat, stlon, phase)
            res.append(100.0 if tt is None else obs - (origin + tt))
        return np.asarray(res, dtype=float)

    try:
        fit = least_squares(
            residuals, np.asarray(x0), bounds=(np.asarray(lower), np.asarray(upper)),
            loss="soft_l1", f_scale=1.5, max_nfev=360,
            x_scale=parameter_scales, diff_step=1e-4,
        )
    except Exception as exc:
        raise HTTPException(422, f"Falló la inversión hipocentral: {exc}") from exc

    lat, lon, depth, origin_offset = unpack(fit.x)
    origin = origin_reference + origin_offset
    resids = residuals(fit.x)
    rms = float(np.sqrt(np.mean(np.square(resids))))
    unique_station_points = {
        (row[5], row[6]): (row[2], row[3], row[4] * 1000.0)
        for row in observations
    }
    station_geometry = []
    for (net, sta), (slat, slon, elevation) in unique_station_points.items():
        distance_m, azimuth, back_azimuth = gps2dist_azimuth(lat, lon, slat, slon)
        station_geometry.append({
            "network": net, "station": sta,
            "distanceKm": round(float(distance_m) / 1000.0, 1),
            "azimuthDeg": round(float(azimuth) % 360.0, 1),
            "elevationM": round(float(elevation), 1),
        })
    azimuths = sorted(row["azimuthDeg"] for row in station_geometry)
    circular = azimuths + ([azimuths[0] + 360] if azimuths else [])
    gap = max((circular[i + 1] - circular[i] for i in range(len(circular) - 1)), default=360.0)
    phase_p_count = sum(1 for row in observations if row[1] == "P")
    phase_s_count = sum(1 for row in observations if row[1] == "S")

    condition_number = None
    column_norms = np.zeros(fit.jac.shape[1], dtype=float)
    try:
        column_norms = np.linalg.norm(fit.jac, axis=0)
        if np.all(column_norms > 0):
            singular = np.linalg.svd(fit.jac * parameter_scales, compute_uv=False)
            if len(singular) == fit.jac.shape[1] and singular[-1] > 0:
                condition_number = float(singular[0] / singular[-1])
    except Exception:
        condition_number = None

    condition_limit = 1e8 if two_station_mode else 1e6
    well_conditioned = condition_number is not None and condition_number < condition_limit
    if not fit.success:
        quality = "Inversión sin convergencia: revisar llegadas"
    elif not well_conditioned:
        quality = "Solución mal condicionada: ubicación inestable"
    elif two_station_mode:
        quality = "Solución bilateral preliminar · profundidad fijada a 10 km · baja confianza"
    elif len(unique) >= 6 and phase_p_count > 0 and phase_s_count > 0 and rms <= 1.0 and gap <= 180:
        quality = "Geometría/residuales relativamente favorables"
    elif len(unique) >= 3 and phase_p_count > 0 and phase_s_count > 0 and rms <= 2.5 and gap <= 270:
        quality = "Solución preliminar: revisar"
    else:
        quality = "Solución débil: requiere más estaciones o mejor cobertura"

    residual_rows = []
    for (obs, phase, stlat, stlon, elevation_km, net, sta, source), res in zip(observations, resids):
        residual_rows.append({
            "network": net, "station": sta, "phase": phase,
            "observed": datetime.fromtimestamp(obs, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "residualSeconds": round(float(res), 3), "source": source,
            "flag": "revisar" if abs(float(res)) > 2.0 else "ok",
        })

    uncertainty = None
    try:
        n_params = fit.jac.shape[1]
        dof = max(1, len(resids) - n_params)
        if (len(column_norms) == n_params and np.all(column_norms > 0)
                and condition_number is not None and condition_number < condition_limit):
            variance = float(np.sum(np.square(resids)) / dof)
            if variance > 1e-10:
                cov = np.linalg.inv(fit.jac.T @ fit.jac) * variance
                lat_sigma = math.sqrt(max(cov[0, 0], 0))
                lon_sigma = math.sqrt(max(cov[1, 1], 0))
                origin_sigma = math.sqrt(max(cov[-1, -1], 0))
                horizontal_km = math.hypot(lat_sigma * 111.32, lon_sigma * 111.32 * math.cos(math.radians(lat)))
                uncertainty = {
                    "latitudeDeg": round(float(lat_sigma), 4),
                    "longitudeDeg": round(float(lon_sigma), 4),
                    "depthKm": None if two_station_mode else round(math.sqrt(max(cov[2, 2], 0)), 2),
                    "originSeconds": round(float(origin_sigma), 2),
                    "horizontalKm": round(float(horizontal_km), 1),
                }
    except Exception:
        uncertainty = None

    return {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "depthKm": round(depth, 1),
        "depthConstrained": two_station_mode,
        "depthConstraintKm": 10.0 if two_station_mode else None,
        "originTime": datetime.fromtimestamp(origin, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "rmsSeconds": round(rms, 3),
        "azimuthalGapDeg": round(float(gap), 1),
        "quality": quality,
        "model": model_name,
        "usedPicks": len(observations),
        "usedStations": len(unique),
        "picksP": phase_p_count,
        "picksS": phase_s_count,
        "stationGeometry": station_geometry,
        "conditionNumber": round(condition_number, 2) if condition_number is not None and math.isfinite(condition_number) else None,
        "depthAtSearchBoundary": False if two_station_mode else bool(depth <= 0.5 or depth >= 699.5),
        "uncertainty": uncertainty,
        "residuals": residual_rows,
        "converged": bool(fit.success),
        "message": str(fit.message),
        "warning": ("Solución bilateral experimental: dos estaciones con P y S; profundidad fijada a 10 km para obtener un epicentro y distancia preliminares. Incertidumbre elevada; no es una localización oficial. " if two_station_mode else "") +
                   "Solución basada en IASP91/AK135. Revisa residuales, cobertura azimutal, estabilidad e incertidumbre; no equivale a una localización oficial del CSN.",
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
MAX_SEEDLINK_STATIONS = int(os.getenv("MAX_SEEDLINK_STATIONS", "64"))
MAX_EVENT_STATIONS = int(os.getenv("MAX_EVENT_STATIONS", "64"))
MAX_FDSN_FALLBACK_STATIONS = int(os.getenv("MAX_FDSN_FALLBACK_STATIONS", "48"))
FDSN_POLL_INTERVAL = int(os.getenv("FDSN_POLL_INTERVAL", "60"))
FDSN_WINDOW_SECONDS = int(os.getenv("FDSN_WINDOW_SECONDS", "90"))
FDSN_DATA_DELAY_SECONDS = int(os.getenv("FDSN_DATA_DELAY_SECONDS", "18"))

DEFAULT_MONITOR_SETTINGS: dict[str, Any] = {
    "region": {"minlatitude": -60.0, "maxlatitude": -15.0, "minlongitude": -115.0, "maxlongitude": -65.0},
    "seedlinkEnabled": SEEDLINK_ENABLED,
    "maxSeedLinkStations": min(MAX_SEEDLINK_STATIONS, 64),
    "maxFdsnStations": min(MAX_FDSN_FALLBACK_STATIONS, 48),
    "fdsnPollIntervalSeconds": FDSN_POLL_INTERVAL,
    "fdsnWindowSeconds": max(90, FDSN_WINDOW_SECONDS),
    "fdsnDelaySeconds": FDSN_DATA_DELAY_SECONDS,
    "filterLowHz": 0.5,
    "filterHighHz": 10.0,
    "staSeconds": 0.5,
    "ltaSeconds": 8.0,
    "triggerOn": 2.8,
    "triggerOff": 1.1,
    "minimumCandidateRatio": 2.8,
    "associationWindowSeconds": 600,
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
        "maxSeedLinkStations": (2, 64), "maxFdsnStations": (2, 48),
        "fdsnPollIntervalSeconds": (30, 180), "fdsnWindowSeconds": (30, 180),
        "fdsnDelaySeconds": (5, 45), "associationWindowSeconds": (120, 720),
    }
    float_ranges = {
        "filterLowHz": (0.05, 5.0), "filterHighHz": (1.0, 20.0),
        "staSeconds": (0.2, 2.0), "ltaSeconds": (4.0, 30.0),
        "triggerOn": (2.0, 10.0), "triggerOff": (1.0, 4.0),
        "minimumCandidateRatio": (2.5, 10.0), "maximumRmsSeconds": (0.8, 4.0),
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
            result[key] = value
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
    if result["fdsnWindowSeconds"] <= result["fdsnDelaySeconds"]:
        raise ValueError("La ventana FDSN debe ser mayor que el retardo de datos.")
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


class _AutoNetworkAssociator:
    """Conservative multi-station association with asynchronous location and magnitude workers."""
    def __init__(self, emit, min_stations: int = 2, max_stations: int = MAX_EVENT_STATIONS, magnitude_callback=None,
                 association_window_seconds: int = 600, maximum_rms_seconds: float = 2.5,
                 maximum_gap_degrees: float = 270.0, magnitude_switch_threshold: float = 4.5):
        from collections import deque
        self.emit = emit
        self.magnitude_callback = magnitude_callback
        self.min_stations = max(2, min(20, int(min_stations)))
        self.max_stations = max(self.min_stations, min(MAX_EVENT_STATIONS, int(max_stations)))
        self.association_window_seconds = max(120, min(720, int(association_window_seconds)))
        self.maximum_rms_seconds = max(0.8, min(4.0, float(maximum_rms_seconds)))
        self.maximum_gap_degrees = max(120.0, min(300.0, float(maximum_gap_degrees)))
        self.magnitude_switch_threshold = max(3.5, min(6.5, float(magnitude_switch_threshold)))
        self.picks = deque(maxlen=500)
        self.attempted: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self.candidates: list[dict[str, Any]] = []
        self.last_attempt = 0.0
        self._lock = threading.Lock()
        self._solve_lock = threading.Lock()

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

    def _publish_network_candidate(self, cluster: list[dict[str, Any]], recent: list[dict[str, Any]] | None = None):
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
            "minimumStations": self.min_stations,
            "maximumStations": self.max_stations,
            "pCount": len({(p["network"], p["station"]) for p in p_rows}),
            "sCount": len([p for p in observed_cluster if p.get("phase") == "S"]),
            "stationLocations": list(station_rows.values()),
            "picks": observed_cluster[:80],
            "solution": None,
            "magnitude": {"status": "awaiting_location", "ML": None, "Mw": None, "Mww": None,
                          "preferred": None, "message": "La red detectó actividad compatible. Esperando fases adicionales para intentar localizar y calcular magnitud."},
            "reviewStatus": "Posible actividad sísmica · asociación P en curso; todavía no es un terremoto confirmado.",
        }
        with self._lock:
            match_index = None
            for index, old in enumerate(self.events):
                if old.get("status") != "network_candidate":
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
            p_rows = [p for p in recent if p.get("phase") == "P"]
            best_cluster = self._best_p_cluster(recent)
            detected_stations = {(p["network"], p["station"]) for p in best_cluster}
        self.emit({
            "type": "association", "status": "collecting",
            "stations": len(detected_stations), "minimum": self.min_stations,
            "maximum": self.max_stations, "picks": len(best_cluster),
            "message": f"{len(detected_stations)} de {self.min_stations} estaciones con llegadas P temporal y espacialmente compatibles.",
        })
        # Publish an actionable network alert as soon as P detections associate;
        # location and magnitude remain separate, later quality-controlled steps.
        if len(detected_stations) >= self.min_stations:
            self._publish_network_candidate(best_cluster, recent)
        self._try_solve()

    def _try_solve(self):
        now = time.time()
        if now - self.last_attempt < 8 or self._solve_lock.locked():
            return
        with self._lock:
            if now - self.last_attempt < 8 or self._solve_lock.locked():
                return
            recent = list(self.picks)
        p_cluster = self._best_p_cluster(recent)
        if len({(p["network"], p["station"]) for p in p_cluster}) < self.min_stations:
            return

        selected: list[dict[str, Any]] = []
        for p_pick in sorted(p_cluster, key=lambda row: row["time"]):
            selected.append(p_pick)
            p_time = parse_utc(p_pick["time"]).timestamp()
            matching_s = [
                row for row in recent
                if row.get("phase") == "S"
                and (row["network"], row["station"]) == (p_pick["network"], p_pick["station"])
                and 0.8 <= parse_utc(row["time"]).timestamp() - p_time <= 180.0
            ]
            if matching_s:
                # Prefer the strongest compatible horizontal onset for this station.
                selected.append(max(matching_s, key=lambda row: float(row.get("candidateRatio", row.get("score", 0)) or 0)))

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
        # An associated P-only network remains visible as a candidate. Location
        # starts only when at least one physically compatible S pick has arrived.
        if p_count < self.min_stations or s_count < 1:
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
        thread = threading.Thread(
            target=self._solve_cluster,
            args=(selected, len(station_rows)),
            name="sismo-auto-location", daemon=True,
        )
        thread.start()

    def _solve_cluster(self, selected: list[dict[str, Any]], station_count: int):
        try:
            solver_picks = [PickInput(
                network=p["network"], station=p["station"], latitude=p["latitude"],
                longitude=p["longitude"], elevation=p.get("elevation", 0),
                phase=p["phase"], time=p["time"], source="auto", confirmed=True,
            ) for p in selected]
            try:
                solution = locate_solution(solver_picks, "iasp91")
            except Exception as exc:
                detail = getattr(exc, "detail", None) or str(exc) or exc.__class__.__name__
                diagnostic = {
                    "status": "sin_solucion",
                    "message": str(detail)[:180],
                    "stations": station_count,
                    "picks": len(selected),
                }
                self.emit({"type": "association", **diagnostic})
                # A solver exception must not erase or strand the network alert.
                # Attach the reason to the candidate so it remains actionable.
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
                return
            condition = solution.get("conditionNumber")
            two_station_preliminary = bool(solution.get("depthConstrained") and solution.get("usedStations") == 2)
            # A bilateral solution has a fixed trial depth and is explicitly low-confidence.
            # Do not apply the normal azimuthal-gap rejection to a two-station pair:
            # its gap is intrinsically poorly constrained, but the amplitudes can still
            # provide a useful preliminary ML when response-corrected records exist.
            # Two stations cannot resolve an unconstrained depth and often produce a
            # high Jacobian condition number. We still retain a converged bilateral
            # solution for a *preliminary magnitude attempt* when timing residuals
            # are bounded and coordinates are finite. The UI labels it low-confidence;
            # it is never promoted to a robust hypocentre or official event.
            if two_station_preliminary:
                quality_ok = bool(
                    solution.get("converged")
                    and math.isfinite(float(solution.get("latitude", math.nan)))
                    and math.isfinite(float(solution.get("longitude", math.nan)))
                    and -60.0 <= float(solution.get("latitude", 999)) <= -15.0
                    and -115.0 <= float(solution.get("longitude", 999)) <= -65.0
                    and float(solution.get("rmsSeconds", 999)) <= max(self.maximum_rms_seconds, 4.5)
                )
            else:
                quality_ok = bool(
                    solution.get("converged")
                    and condition is not None and condition < 1e6
                    and not solution.get("depthAtSearchBoundary")
                    and solution.get("rmsSeconds", 999) <= self.maximum_rms_seconds
                    and solution.get("azimuthalGapDeg", 360) <= self.maximum_gap_degrees
                )
            accepted = bool(quality_ok and self.min_stations <= solution.get("usedStations", 0) <= self.max_stations)
            if not accepted:
                diagnostic = {
                    "status": "debil", "message": "Se detectó actividad en varias estaciones, pero la geometría o los residuales todavía no permiten una localización aceptable.",
                    "stations": station_count, "picks": len(selected),
                    "rmsSeconds": solution.get("rmsSeconds"),
                    "azimuthalGapDeg": solution.get("azimuthalGapDeg"),
                    "conditionNumber": solution.get("conditionNumber"),
                    "quality": solution.get("quality"),
                }
                self.emit({"type": "association", **diagnostic})
                # Attach the failed solution attempt to the matching network
                # candidate so the user can see why no epicentre was published.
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
                return
            origin = solution["originTime"]
            lat = float(solution["latitude"])
            lon = float(solution["longitude"])
            origin_ts = parse_utc(origin).timestamp()
            detected_event = None
            with self._lock:
                duplicate_index = None
                selected_station_ids = {(p["network"], p["station"]) for p in selected}
                selected_first_arrival = min(parse_utc(p["time"]).timestamp() for p in selected if p.get("phase") == "P")
                candidate_index = None
                for index, old in enumerate(self.events):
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
                    "id": f"SC-{int(origin_ts)}-{lat:+.2f}-{lon:+.2f}",
                    "detectedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "status": "preliminar_baja_confianza" if solution.get("depthConstrained") else "preliminar",
                    "stationCount": solution.get("usedStations", station_count),
                    "pickCount": solution.get("usedPicks", len(selected)),
                    "minimumStations": self.min_stations,
                    "maximumStations": self.max_stations,
                    "solution": solution,
                    "picks": selected,
                    "magnitude": {
                        "status": "processing", "threshold": self.magnitude_switch_threshold,
                        "branch": "por determinar", "ML": None, "Mw": None, "Mww": None,
                        "preferred": None,
                        "message": "Calculando amplitudes Wood–Anderson y evaluando el método espectral.",
                    },
                    "reviewStatus": ("Solución bilateral de muy baja confianza; profundidad fijada a 10 km. La magnitud es un cálculo separado y también preliminar." if solution.get("depthConstrained") else "Automático experimental; requiere revisión sismológica."),
                    "magnitudeEligibility": "preliminary_two_station" if solution.get("depthConstrained") else "network_solution",
                }
                if candidate_index is not None:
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


class _AutomaticMonitorWorker:
    """One session-scoped acquisition worker. Tries SeedLink, then FDSN polling fallback."""
    def __init__(self, out_queue: queue.Queue, min_stations: int = 2, max_stations: int = MAX_EVENT_STATIONS,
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
        self.buffers: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.buffer_lock = threading.RLock()
        self.magnitude_active: set[str] = set()
        self.magnitude_pending: dict[str, dict[str, Any]] = {}
        self.magnitude_lock = threading.Lock()
        self.mww_retry_timers: dict[str, threading.Timer] = {}
        self.mww_retry_lock = threading.Lock()
        self.last_pick_eval: dict[tuple[str, str, str, str], float] = {}
        self.last_trace_emit: dict[tuple[str, str, str, str], float] = {}
        self.pick_signatures: set[str] = set()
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
        )
        self.mode = ""
        # Live acquisition and detector observability. These counters distinguish
        # "no earthquake detected" from "no waveform is reaching the detector".
        self.trace_packets_received = 0
        self.detected_pick_count = 0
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
        self._run_fdsn_fallback()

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
        no_data_timeout = max(25.0, float(os.getenv("SEEDLINK_NO_DATA_TIMEOUT_SECONDS", "40")))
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
            self.emit({"type": "status", "status": "processing_warning", "message": f"No se pudo procesar una traza: {str(exc)[:140]}"})

    def _start_event_magnitude(self, event: dict[str, Any]):
        """Queue the latest event revision; rerun after new stations improve it."""
        event_id = str(event.get("id", ""))
        if not event_id:
            return
        snapshot = json.loads(json.dumps(event))
        with self.magnitude_lock:
            if event_id in self.magnitude_active:
                # A better duplicate solution can arrive while a magnitude job is
                # downloading StationXML. Keep only the newest revision to avoid
                # overlapping identical network requests.
                self.magnitude_pending[event_id] = snapshot
                return
            self.magnitude_active.add(event_id)
        threading.Thread(
            target=self._magnitude_worker,
            args=(event_id, snapshot),
            name="sismo-event-magnitude", daemon=True,
        ).start()

    def _magnitude_worker(self, event_id: str, event: dict[str, Any]):
        current = event
        try:
            # Wait until the predicted S-wave amplitude windows have had time
            # to enter the rolling buffers. Association can finish as soon as
            # the first S pick appears, while more distant event stations may
            # receive S later. Bound the wait to protect session resources.
            try:
                from obspy.taup import TauPyModel
                solution = current.get("solution") or {}
                origin_ts = parse_utc(solution.get("originTime")).timestamp()
                depth_km = float(solution.get("depthKm", 10.0))
                taup = TauPyModel("iasp91")
                expected_s_ends = []
                for pick in current.get("picks", []):
                    if str(pick.get("phase", "")).upper() != "P":
                        continue
                    meta = self.station_map.get((str(pick.get("network", "")), str(pick.get("station", ""))))
                    if not meta:
                        continue
                    predicted_s = _predict_s_arrival_epoch(
                        taup, origin_ts, depth_km, float(solution["latitude"]), float(solution["longitude"]),
                        float(meta["latitude"]), float(meta["longitude"]),
                    )
                    if predicted_s is not None:
                        expected_s_ends.append(predicted_s + 16.5)
                ready_epoch = max(expected_s_ends) if expected_s_ends else time.time() + 18.0
                wait_seconds = max(0.0, min(90.0, ready_epoch - time.time()))
            except Exception:
                wait_seconds = 18.0
            if self.stop_event.wait(wait_seconds):
                return
            while not self.stop_event.is_set():
                self._calculate_event_magnitude(current)
                with self.magnitude_lock:
                    current = self.magnitude_pending.pop(event_id, None)
                    if current is None:
                        self.magnitude_active.discard(event_id)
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

            # One FDSN Station bulk POST for all missing event channels. This is
            # substantially faster and more reliable than serial requests per station.
            if cache_misses:
                start_ts = min(event_times) - 25.0 if event_times else now_epoch - 30.0
                end_ts = max(event_times) + 30.0 if event_times else now_epoch
                start_iso = datetime.fromtimestamp(start_ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                end_iso = datetime.fromtimestamp(end_ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                bulk_lines = []
                for station_key, keys in cache_misses.items():
                    for key in keys:
                        loc = key[2] if key[2] else "--"
                        bulk_lines.append(f"{key[0]} {key[1]} {loc} {key[3]} {start_iso} {end_iso}")
                try:
                    response = HTTP.post(
                        STATION_URL,
                        params={"format": "xml", "level": "response", "includerestricted": "false"},
                        data="\n".join(bulk_lines),
                        headers={"Content-Type": "text/plain"},
                        timeout=(5, 35),
                    )
                    if response.status_code >= 400 or not response.content:
                        raise RuntimeError(f"StationXML bulk HTTP {response.status_code}: {response.text[:180]}")
                    bulk_inventory = read_inventory(io.BytesIO(response.content), format="STATIONXML")
                    with self.response_inventory_lock:
                        for station_key in cache_misses:
                            station_inventory = bulk_inventory.select(network=station_key[0], station=station_key[1])
                            if station_inventory and any(ch.response is not None for net in station_inventory for sta in net for ch in sta):
                                self.response_inventory_cache[station_key] = station_inventory
                                self.response_inventory_cache_expiry[station_key] = time.time() + 6 * 3600
                                response_inventories[station_key] = station_inventory
                except Exception as bulk_exc:
                    # Compatibility fallback for Station services that do not
                    # accept bulk POST. Run station requests concurrently, not serially.
                    def fetch_one(station_key, keys):
                        channel_codes = sorted({key[3] for key in keys})
                        locations = sorted({key[2] if key[2] else "--" for key in keys})
                        params = {
                            "format": "xml", "level": "response", "network": station_key[0],
                            "station": station_key[1], "location": ",".join(locations),
                            "channel": ",".join(channel_codes), "starttime": start_iso,
                            "endtime": end_iso, "includerestricted": "false",
                        }
                        r = HTTP.get(STATION_URL, params=params, timeout=(4, 18))
                        if r.status_code >= 400 or not r.content:
                            raise RuntimeError(f"StationXML HTTP {r.status_code}: {r.text[:120]}")
                        return station_key, read_inventory(io.BytesIO(r.content), format="STATIONXML")
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        future_map = {pool.submit(fetch_one, key, keys): key for key, keys in cache_misses.items()}
                        for future in as_completed(future_map):
                            try:
                                station_key, station_inventory = future.result(timeout=22)
                                if station_inventory and any(ch.response is not None for net in station_inventory for sta in net for ch in sta):
                                    with self.response_inventory_lock:
                                        self.response_inventory_cache[station_key] = station_inventory
                                        self.response_inventory_cache_expiry[station_key] = time.time() + 6 * 3600
                                    response_inventories[station_key] = station_inventory
                            except Exception:
                                # The station-level reason is attached below.
                                pass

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
                                            "message": "El CSN no entregó StationXML con respuesta para los canales detectados."})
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
                    tr = Trace(data=buf["data"], header={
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
                        tr.detrend("demean")
                        tr.detrend("linear")
                        tr.taper(max_percentage=0.04, type="cosine")
                        tr.remove_response(
                            inventory=channel_inventory, output="DISP", pre_filt=(f1, f2, f3, f4),
                            water_level=60, zero_mean=False, taper=False,
                        )
                    except Exception as exc:
                        response_failures.append({"channel": key[3], "reason": str(exc)[:180]})
                        continue

                    response_ok += 1
                    # Standard local magnitude is measured on horizontal components.
                    if component in {"N", "E", "1", "2"}:
                        wa = wood_anderson_measurement(tr, phase_windows)
                        if wa.get("amplitudeMm") is not None:
                            station_ml_amplitudes.append({
                                "amplitudeMm": float(wa["amplitudeMm"]), "channel": key[3],
                                "windowAmplitudes": wa.get("windowAmplitudes", []),
                                "measurement": wa.get("measurement"),
                            })
                            component_amplitudes.append({"channel": key[3], "amplitudeMm": round(float(wa["amplitudeMm"]), 6)})
                        else:
                            response_failures.append({"channel": key[3], "reason": wa.get("message", "No se obtuvo amplitud Wood–Anderson.")})

                    if component in {"N", "E", "1", "2"} and s_time is not None:
                        # For Brune the S window and preceding noise must both be present.
                        station_brune_candidates.append({
                            "trace": tr.copy(),
                            "signalWindow": (s_time + 0.25, s_time + 12.25),
                            # Use a true pre-event noise window, independent of S-P
                            # separation. The former min(P-2, S-15) expression could
                            # collapse to a zero-length window for distant stations.
                            "noiseWindow": (p_time - 18.0, p_time - 2.0),
                            "distanceKm": hypocentral_km,
                            "network": station_key[0], "station": station_key[1],
                        })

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
                    "stationMagnitudeRows": len(ml_rows),
                    "stationsWithBothPhases": sum(1 for phases in picks_by_station.values() if "P" in phases and "S" in phases),
                    "bulkStationXmlUsed": bool(cache_misses),
                    "responseInventoryCacheHits": len(response_inventories) - len(cache_misses),
                    "message": "Se usan amplitudes horizontales en Wood–Anderson. El motor registra por estación y canal los motivos de descarte; las cuentas instrumentales nunca se convierten directamente en magnitud.",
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
        except Exception as exc:
            magnitude = {
                "status": "error", "ML": None, "Mw": None, "Mww": None, "preferred": None,
                "message": f"Error en cálculo de magnitud: {str(exc)[:220]}",
                "warning": "No se generó una magnitud. Revisa el detalle de error y la respuesta instrumental de las estaciones.",
            }
            self.emit({"type": "magnitude", "eventId": event_id, "magnitude": magnitude})

    def _process_trace(self, trace):
        from obspy import Trace
        net = str(getattr(trace.stats, "network", ""))
        sta = str(getattr(trace.stats, "station", ""))
        loc = str(getattr(trace.stats, "location", ""))
        cha = str(getattr(trace.stats, "channel", ""))
        key = (net, sta, loc, cha)
        meta = self.station_map.get((net, sta))
        if not meta or not len(trace.data):
            return
        sr = float(trace.stats.sampling_rate)
        # Keep the long rolling archive in float32 to fit more stations/channels
        # within the free web-service memory budget. Processing snapshots are
        # promoted to float64 immediately before filtering and inversion.
        data = np.asarray(trace.data, dtype=np.float32)
        start_ts = _time_epoch(trace.stats.starttime)
        with self.buffer_lock:
            self.buffers[key] = merge_waveform_buffer(
                self.buffers.get(key), data, start_ts, trace.stats.starttime, sr,
                max_history_seconds=720.0,
            )
            current = self.buffers[key]
            current_data = np.asarray(current["data"], dtype=np.float64).copy()
            current_start = current["start"]
        now = time.time()
        self.trace_packets_received += 1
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
                    candidate = detect_recent_candidate(
                        analysis_trace, phase, recent_seconds=95.0,
                        sta_seconds=self.settings["staSeconds"], lta_seconds=self.settings["ltaSeconds"],
                        trigger_on=self.settings["triggerOn"], trigger_off=self.settings["triggerOff"],
                    )
                    if candidate and float(candidate.get("candidateRatio", 0)) >= self.settings["minimumCandidateRatio"]:
                        when = parse_utc(candidate["time"]).timestamp()
                        sig = f"{net}.{sta}.{phase}.{round(when / 3)}"
                        if sig not in self.pick_signatures:
                            if len(self.pick_signatures) > 5000:
                                self.pick_signatures.clear()
                            self.pick_signatures.add(sig)
                            self.detected_pick_count += 1
                            pick = {
                                **candidate, "network": net, "station": sta,
                                "latitude": meta["latitude"], "longitude": meta["longitude"],
                                "elevation": meta.get("elevation", 0), "confirmed": False,
                            }
                            self.emit({"type": "pick", "pick": pick})
                            self.associator.add(pick)
                except Exception as exc:
                    # Do not silently swallow a failed detection pass. Throttle
                    # to one warning per channel so noisy feeds cannot flood the
                    # WebSocket queue, while preserving a useful diagnosis.
                    if key not in self._warned_processing_keys:
                        self._warned_processing_keys.add(key)
                        self.emit({
                            "type": "status", "status": "processing_warning",
                            "message": f"Detector {net}.{sta}.{cha}: {str(exc)[:160]}",
                        })

        if now - self.last_trace_emit.get(key, 0) >= 8:
            self.last_trace_emit[key] = now
            samples = downsample(current_data, max_points=260)
            peak = float(np.nanmax(np.abs(current_data))) if len(current_data) else 0.0
            filtered_samples = []
            ratio_samples = []
            ratio_peak = 0.0
            try:
                from obspy.signal.trigger import classic_sta_lta
                plot_trace = Trace(data=current_data.copy(), header={
                    "network": net, "station": sta, "location": loc, "channel": cha,
                    "sampling_rate": sr, "starttime": current_start,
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
                       "start": iso_utc(current_start), "end": iso_utc(trace.stats.endtime),
                       "sampleRate": sr, "samples": samples, "filteredSamples": filtered_samples,
                       "ratioSamples": ratio_samples, "ratioPeak": ratio_peak,
                       "triggerOn": self.settings["triggerOn"], "triggerOff": self.settings["triggerOff"],
                       "peak": peak, "lat": meta["latitude"], "lon": meta["longitude"]})

        # Send a low-rate heartbeat so the interface can diagnose a quiet network
        # (data arriving but no picks) separately from a stalled acquisition.
        if now - self.last_telemetry_emit >= 10.0:
            self.last_telemetry_emit = now
            active_stations = sum(1 for seen in self.active_station_last_seen.values() if now - seen <= 120.0)
            recent_candidates = sum(1 for row in self.associator.events if row.get("status") == "network_candidate")
            self.emit({"type": "telemetry", "mode": self.mode,
                       "tracePackets": self.trace_packets_received,
                       "activeStations": active_stations,
                       "detectedPicks": self.detected_pick_count,
                       "networkCandidates": recent_candidates,
                       "lastDataUTC": iso_utc(trace.stats.endtime),
                       "utc": iso_utc(datetime.now(timezone.utc))})

    def _run_fdsn_fallback(self):
        stations = _even_station_sample(self.stations, self.settings["maxFdsnStations"])
        if len(stations) < 2:
            self.emit({"type": "error", "message": "El respaldo FDSN necesita al menos dos estaciones con canales verticales y horizontales."})
            return
        self.mode = "fdsn_poll"
        self.emit({"type": "status", "status": "streaming", "mode": "fdsn_poll",
                   "message": (f"Respaldo FDSN automático: {len(stations)} estaciones consultadas en ventanas de "
                               f"{self.settings["fdsnWindowSeconds"]} s cada {self.settings["fdsnPollIntervalSeconds"]} s. No es transmisión continua."),
                   "server": "CSN FDSN DataSelect"})
        from obspy import read, UTCDateTime
        while not self.stop_event.is_set():
            cycle_start = time.monotonic()
            end_dt = datetime.now(timezone.utc).timestamp() - self.settings["fdsnDelaySeconds"]
            start_dt = end_dt - self.settings["fdsnWindowSeconds"]
            start_iso = datetime.fromtimestamp(start_dt, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            end_iso = datetime.fromtimestamp(end_dt, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            lines = []
            for station in stations:
                for ch in station["channels"]:
                    location = ch["location"] if ch["location"] else "--"
                    lines.append(f"{station['network']} {station['station']} {location} {ch['channel']} {start_iso} {end_iso}")
            try:
                response = HTTP.post(DATASELECT_URL, data="\n".join(lines),
                                     headers={"Content-Type": "text/plain"}, timeout=38)
                if response.status_code == 204 or not response.content:
                    self.emit({"type": "cycle", "status": "sin_datos", "completedAtUTC": iso_utc(datetime.now(timezone.utc)),
                               "message": "El CSN no devolvió muestras para la ventana reciente; se reintentará."})
                elif response.status_code >= 400:
                    raise RuntimeError(f"CSN DataSelect HTTP {response.status_code}: {response.text[:180]}")
                else:
                    if self.stop_event.is_set():
                        break
                    stream = read(io.BytesIO(response.content), format="MSEED")
                    stream.trim(starttime=UTCDateTime(start_iso), endtime=UTCDateTime(end_iso), pad=False, nearest_sample=False)
                    for trace in stream:
                        if self.stop_event.is_set():
                            break
                        self._process_trace(trace)
                    self.emit({"type": "cycle", "status": "ok", "completedAtUTC": iso_utc(datetime.now(timezone.utc)),
                               "traceCount": len(stream), "stationCount": len(stations),
                               "window": {"start": start_iso, "end": end_iso}})
            except Exception as exc:
                self.emit({"type": "cycle", "status": "error", "completedAtUTC": iso_utc(datetime.now(timezone.utc)),
                           "message": str(exc)[:220]})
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
        "defaultMinimumDetectionStations": 2,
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
        min_stations = int(websocket.query_params.get("minStations", "2"))
        max_stations = int(websocket.query_params.get("maxStations", str(MAX_EVENT_STATIONS)))
    except ValueError:
        await websocket.send_json({"type": "error", "message": "Los límites de estaciones deben ser números enteros."})
        await websocket.close(code=1008)
        _monitor_lock.release()
        return
    if not (2 <= min_stations <= 20 and min_stations <= max_stations <= MAX_EVENT_STATIONS):
        await websocket.send_json({"type": "error", "message": f"Límites inválidos: mínimo 2–20 y máximo automático hasta {MAX_EVENT_STATIONS} estaciones."})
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
