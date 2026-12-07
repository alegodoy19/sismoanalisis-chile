from __future__ import annotations

import io
import math
import os
from datetime import datetime, timezone
from typing import Any
from pathlib import Path
from xml.etree import ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

CSN_BASE = "https://eew.csn.uchile.cl/fdsnws"
STATION_URL = f"{CSN_BASE}/station/1/query"
DATASELECT_URL = f"{CSN_BASE}/dataselect/1/query"
AVAILABILITY_URL = f"{CSN_BASE}/availability/1/query"
HTTP = requests.Session()
HTTP.headers.update({"User-Agent": "SismoAnalisisChile/0.4 (research; hosted web app)"})
BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="SismoAnálisis Chile", version="0.4.0")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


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
    picks: list[PickInput] = Field(min_length=4, max_length=80)
    model: str = "iasp91"


class MonitorCycleRequest(BaseModel):
    """A short polling window requested by an active browser monitor session."""
    start: str
    end: str
    stations: list[StationSelection] = Field(min_length=4, max_length=6)
    filterLow: float = Field(default=0.5, ge=0.05, le=20)
    filterHigh: float = Field(default=10.0, ge=0.2, le=40)


class MonitorLocateRequest(BaseModel):
    """Experimental automatic location from unconfirmed network picks."""
    picks: list[PickInput] = Field(min_length=4, max_length=80)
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


@app.get("/api/health")
def health():
    """Distinguish a running local app from a reachable CSN data service."""
    checks: dict[str, Any] = {}
    targets = {
        "station": f"{CSN_BASE}/station/1/version",
        "dataselect": f"{CSN_BASE}/dataselect/1/version",
        "availability": f"{CSN_BASE}/availability/1/version",
    }

    def probe(name: str, url: str):
        try:
            response = requests.get(url, timeout=5, headers={"User-Agent": "SismoAnalisisChile/0.4"})
            return name, {
                "ok": response.status_code == 200,
                "httpStatus": response.status_code,
                "version": response.text.strip()[:80] if response.status_code == 200 else None,
                "error": None if response.status_code == 200 else f"HTTP {response.status_code}",
            }
        except requests.RequestException as exc:
            return name, {"ok": False, "httpStatus": None, "version": None, "error": str(exc)[:180]}

    with ThreadPoolExecutor(max_workers=3) as pool:
        for name, result in pool.map(lambda item: probe(*item), targets.items()):
            checks[name] = result
    return {
        "ok": True,
        "app": "SismoAnálisis Chile",
        "version": "0.4.0",
        "source": "CSN FDSN Web Services",
        "csnConnected": checks["station"]["ok"] and checks["dataselect"]["ok"],
        "services": checks,
        "station_service": STATION_URL,
        "dataselect_service": DATASELECT_URL,
        "availability_service": AVAILABILITY_URL,
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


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
            headers={"Content-Type": "text/plain", "User-Agent": "SismoAnalisisChile/0.4"},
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
    if len(unique_stations) < 4 or p_count < 4 or s_count < 1:
        raise HTTPException(400, "Se requieren al menos 4 estaciones con fase P distribuida y al menos 1 fase S para intentar la localización automática.")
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
    result["eligibleForReview"] = bool(
        result.get("converged")
        and result.get("conditionNumber") is not None
        and result.get("conditionNumber") < 1e6
        and not result.get("depthAtSearchBoundary")
        and (
            (
                result.get("quality") == "Solución preliminar: revisar"
                and result.get("usedStations", 0) >= 4
                and result.get("rmsSeconds", 999) <= 2.5
                and result.get("azimuthalGapDeg", 360) <= 270
            )
            or (
                result.get("quality") == "Geometría/residuales relativamente favorables"
                and result.get("usedStations", 0) >= 6
                and result.get("rmsSeconds", 999) <= 1.0
                and result.get("azimuthalGapDeg", 360) <= 180
            )
        )
    )
    return result


def locate_solution(picks: list[PickInput], model_name: str):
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
    if len(observations) < 4 or len(unique) < 3:
        raise HTTPException(400, "Se necesitan al menos 4 llegadas P/S distribuidas en 3 estaciones para intentar la localización.")

    try:
        from obspy.geodetics import gps2dist_azimuth, locations2degrees
        from obspy.taup import TauPyModel
        from scipy.optimize import least_squares
    except ImportError as exc:
        raise HTTPException(503, "Faltan dependencias de cálculo sismológico en el servidor. Revisa la compilación y las dependencias del despliegue.") from exc

    taup = TauPyModel(model=model_name)
    lat0 = float(np.mean([s[0] for s in stations]))
    lon0 = float(np.mean([s[1] for s in stations]))
    depth0 = 30.0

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

    st_lats = [s[0] for s in stations]
    st_lons = [s[1] for s in stations]
    lat_bounds = (max(-75.0, min(st_lats) - 8.0), min(-5.0, max(st_lats) + 8.0))
    lon_bounds = (max(-100.0, min(st_lons) - 10.0), min(-55.0, max(st_lons) + 10.0))
    if lat_bounds[0] >= lat_bounds[1] or lon_bounds[0] >= lon_bounds[1]:
        raise HTTPException(422, "La geometría de estaciones no permite definir límites de búsqueda.")

    # Optimize a relative origin-time offset, not a Unix timestamp (~1.8e9 s).
    # This avoids finite-difference precision problems in the Jacobian.
    origin_reference = obs_min
    lower = [lat_bounds[0], lon_bounds[0], 0.1, -1800.0]
    upper = [lat_bounds[1], lon_bounds[1], 700.0, -0.01]
    origin_offset0 = t00 - origin_reference
    x0 = [min(max(lat0, lower[0] + 0.01), upper[0] - 0.01),
          min(max(lon0, lower[1] + 0.01), upper[1] - 0.01),
          depth0, min(max(origin_offset0, lower[3] + 0.01), upper[3] - 0.01)]

    def residuals(x):
        lat, lon, depth, origin_offset = x
        origin = origin_reference + origin_offset
        res = []
        for obs, phase, stlat, stlon, *_ in observations:
            tt = travel(lat, lon, depth, stlat, stlon, phase)
            if tt is None:
                res.append(100.0)
            else:
                res.append(obs - (origin + tt))
        return np.asarray(res, dtype=float)

    try:
        fit = least_squares(
            residuals, np.asarray(x0), bounds=(np.asarray(lower), np.asarray(upper)),
            loss="soft_l1", f_scale=1.5, max_nfev=300, x_scale=[1.0, 1.0, 40.0, 30.0],
            diff_step=1e-4,
        )
    except Exception as exc:
        raise HTTPException(422, f"Falló la inversión hipocentral: {exc}") from exc

    lat, lon, depth, origin_offset = [float(v) for v in fit.x]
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

    # Estimate numerical conditioning on scaled parameters before quality grading.
    # Raw latitude/longitude/depth/time columns have very different units.
    condition_number = None
    column_norms = np.zeros(4, dtype=float)
    try:
        parameter_scales = np.asarray([1.0, 1.0, 40.0, 30.0])
        column_norms = np.linalg.norm(fit.jac, axis=0)
        if np.all(column_norms > 0):
            singular = np.linalg.svd(fit.jac * parameter_scales, compute_uv=False)
            if len(singular) >= 4 and singular[-1] > 0:
                condition_number = float(singular[0] / singular[-1])
    except Exception:
        condition_number = None

    well_conditioned = condition_number is not None and condition_number < 1e6
    if not fit.success:
        quality = "Inversión sin convergencia: no aceptar sin revisión"
    elif not well_conditioned:
        quality = "Solución mal condicionada: ubicación/profundidad inestables"
    elif len(unique) >= 6 and phase_p_count > 0 and phase_s_count > 0 and rms <= 1.0 and gap <= 180:
        quality = "Geometría/residuales relativamente favorables"
    elif len(unique) >= 4 and phase_p_count > 0 and phase_s_count > 0 and rms <= 2.5 and gap <= 270:
        quality = "Solución preliminar: revisar"
    else:
        quality = "Solución débil: requiere más estaciones, ambas fases o mejor cobertura"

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
        # Do not report misleading uncertainties for a rank-deficient or poorly conditioned solution.
        if len(column_norms) == 4 and np.all(column_norms > 0) and condition_number is not None and condition_number < 1e6:
            dof = max(1, len(resids) - 4)
            variance = float(np.sum(np.square(resids)) / dof)
            if variance <= 1e-10:
                raise ValueError("Residual variance too small for a meaningful formal uncertainty estimate")
            cov = np.linalg.inv(fit.jac.T @ fit.jac) * variance
            lat_sigma = math.sqrt(max(cov[0, 0], 0))
            lon_sigma = math.sqrt(max(cov[1, 1], 0))
            depth_sigma = math.sqrt(max(cov[2, 2], 0))
            origin_sigma = math.sqrt(max(cov[3, 3], 0))
            horizontal_km = math.hypot(lat_sigma * 111.32, lon_sigma * 111.32 * math.cos(math.radians(lat)))
            uncertainty = {
                "latitudeDeg": round(float(lat_sigma), 4),
                "longitudeDeg": round(float(lon_sigma), 4),
                "depthKm": round(float(depth_sigma), 2),
                "originSeconds": round(float(origin_sigma), 2),
                "horizontalKm": round(float(horizontal_km), 1),
            }
    except Exception:
        uncertainty = None

    return {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "depthKm": round(depth, 1),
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
        "depthAtSearchBoundary": bool(depth <= 0.5 or depth >= 699.5),
        "uncertainty": uncertainty,
        "residuals": residual_rows,
        "converged": bool(fit.success),
        "message": str(fit.message),
        "warning": "Solución experimental basada en IASP91/AK135 y picks confirmados por el usuario. Revisa especialmente residuales >2 s, cobertura azimutal, estabilidad de profundidad e incertidumbre. No equivale a una localización oficial del CSN.",
    }


@app.post("/api/locate")
def locate(payload: LocateRequest):
    return locate_solution(payload.picks, payload.model)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8765, reload=False)
