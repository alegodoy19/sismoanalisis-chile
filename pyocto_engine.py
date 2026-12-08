"""PyOcto adapter for SismoAnálisis Chile.

PyOcto is the primary automatic phase associator.  The application still owns
waveform acquisition and phase picking (ObsPy/STA-LTA), and uses its TauP
inversion to refine the preliminary PyOcto hypocentre.

The Chilean network is long and narrow.  We therefore run PyOcto on overlapping
regional station neighbourhoods instead of projecting the whole national
network into one local Cartesian coordinate frame.
"""
from __future__ import annotations

import importlib.metadata
import math
import os
from datetime import datetime, timezone
from typing import Any


class PyOctoUnavailable(RuntimeError):
    """Raised when the PyOcto engine or its runtime dependencies are absent."""


def _haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    r = 6371.0088
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = p2 - p1
    dl = math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(max(0.0, h))))


def _version(package: str) -> str | None:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def engine_status() -> dict[str, Any]:
    """Return dependency state without loading large optional ML models."""
    status: dict[str, Any] = {
        "association": {"name": "PyOcto", "available": False, "version": _version("pyocto")},
        "waveform": {"name": "ObsPy", "available": False, "version": _version("obspy")},
        "travelTimes": {"name": "ObsPy TauP", "available": False, "version": _version("obspy")},
        "picker": {"name": "STA/LTA + AIC", "available": True, "mode": "classical"},
        "mlPicker": {"name": "SeisBench / PhaseNet", "available": False, "optional": True,
                      "note": "No está habilitado: requiere PyTorch y descargar pesos de modelos."},
    }
    try:
        import obspy  # noqa: F401
        status["waveform"]["available"] = True
        from obspy.taup import TauPyModel  # noqa: F401
        status["travelTimes"]["available"] = True
    except Exception as exc:
        status["waveform"]["error"] = str(exc)[:180]
        status["travelTimes"]["error"] = str(exc)[:180]
    try:
        from pyocto.associator import OctoAssociator, VelocityModel0D  # noqa: F401
        status["association"]["available"] = True
    except Exception as exc:
        status["association"]["error"] = str(exc)[:220]
    try:
        import seisbench  # noqa: F401
        status["mlPicker"]["available"] = True
        status["mlPicker"]["version"] = _version("seisbench")
        status["mlPicker"]["note"] = "Instalado; no está activado en el flujo automático."
    except Exception:
        pass
    status["pipelineReady"] = bool(
        status["association"]["available"]
        and status["waveform"]["available"]
        and status["travelTimes"]["available"]
    )
    status["automaticPipeline"] = (
        "ObsPy → PyOcto → TauP iasp91"
        if status["pipelineReady"]
        else "Pipeline científico incompleto: revisar ObsPy, PyOcto y TauP"
    )
    return status


def _build_regional_groups(station_rows: dict[str, dict[str, Any]], radius_km: float,
                           max_regions: int, min_stations: int) -> list[list[str]]:
    """Create overlapping local neighbourhoods, avoiding national-scale CRS bias."""
    ids = list(station_rows)
    coords = {key: (float(station_rows[key]["latitude"]), float(station_rows[key]["longitude"])) for key in ids}
    neighbourhoods: list[tuple[int, tuple[str, ...]]] = []
    for anchor in ids:
        members = tuple(sorted(key for key in ids if _haversine_km(coords[anchor], coords[key]) <= radius_km))
        if len(members) >= min_stations:
            neighbourhoods.append((len(members), members))
    neighbourhoods.sort(key=lambda item: item[0], reverse=True)
    groups: list[list[str]] = []
    for _, members in neighbourhoods:
        # Remove near-duplicate neighbourhoods but retain partly overlapping
        # ones so events near regional boundaries are not lost.
        current = set(members)
        if any(len(current & set(old)) / max(1, len(current | set(old))) >= 0.72 for old in groups):
            continue
        groups.append(list(members))
        if len(groups) >= max_regions:
            break
    return groups


def associate_with_pyocto(
    picks: list[dict[str, Any]],
    min_stations: int = 6,
    minimum_ratio: float = 2.2,
    max_regions: int | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Associate current P/S candidates with PyOcto across regional windows.

    Returns a regular SismoAnálisis association dictionary and diagnostic data.
    PyOcto's homogeneous velocity model is used only to associate/seed a local
    event.  The application must still run the TauP iasp91 refinement before
    claiming a high-confidence location or an independently measured depth.
    """
    try:
        import pandas as pd
        from pyocto.associator import OctoAssociator, VelocityModel0D
    except Exception as exc:
        raise PyOctoUnavailable(f"PyOcto no está disponible: {str(exc)[:180]}") from exc

    min_stations = max(5, min(20, int(min_stations)))
    minimum_ratio = max(1.8, float(minimum_ratio))
    radius_km = float(os.getenv("PYOCTO_REGION_RADIUS_KM", "350"))
    max_regions = max(1, min(8, int(max_regions or os.getenv("PYOCTO_MAX_REGIONS", "5"))))
    pick_window = max(180.0, min(900.0, float(os.getenv("PYOCTO_PICK_WINDOW_SECONDS", "300"))))
    pick_match_tolerance = max(2.0, min(8.0, float(os.getenv("PYOCTO_PICK_MATCH_TOLERANCE", "5.0"))))
    p_velocity = float(os.getenv("PYOCTO_P_VELOCITY_KMS", "6.2"))
    s_velocity = float(os.getenv("PYOCTO_S_VELOCITY_KMS", "3.55"))
    velocity_tolerance = float(os.getenv("PYOCTO_VELOCITY_TOLERANCE_SECONDS", "6.0"))
    max_depth_km = max(100.0, min(700.0, float(os.getenv("PYOCTO_MAX_DEPTH_KM", "700"))))

    valid: list[dict[str, Any]] = []
    p_station_rows: dict[str, dict[str, Any]] = {}
    newest = None
    for source in picks:
        try:
            phase = str(source.get("phase", "")).upper()
            if phase not in {"P", "S"}:
                continue
            network, station = str(source.get("network", "")).strip(), str(source.get("station", "")).strip()
            if not network or not station:
                continue
            epoch = source.get("epoch")
            if epoch is None:
                raw_time = source.get("time")
                if isinstance(raw_time, (int, float)):
                    epoch = float(raw_time)
                else:
                    dt = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    epoch = dt.timestamp()
            epoch = float(epoch)
            lat, lon = float(source["latitude"]), float(source["longitude"])
            elev = float(source.get("elevation", 0.0) or 0.0)
            ratio = float(source.get("candidateRatio", source.get("score", 0)) or 0)
            if not math.isfinite(epoch) or not (-56.5 <= lat <= -16.0) or not (-112 <= lon <= -64):
                continue
            if phase == "P" and (not math.isfinite(ratio) or ratio < minimum_ratio):
                continue
            row = dict(source, network=network, station=station, phase=phase,
                       epoch=epoch, latitude=lat, longitude=lon, elevation=elev,
                       candidateRatio=ratio)
            valid.append(row)
            newest = epoch if newest is None else max(newest, epoch)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue

    diag: dict[str, Any] = {
        "engine": "PyOcto", "version": _version("pyocto") or "0.2.2",
        "status": "collecting", "candidateStations": 0,
        "regionsTried": 0, "regionsQualified": 0, "pickWindowSeconds": pick_window,
        "regionRadiusKm": radius_km, "message": "Esperando suficientes picks P regionales para PyOcto.",
    }
    if newest is None:
        diag["requiredStations"] = min_stations
        diag["message"] = "PyOcto: todavía no hay candidatos P/S utilizables."
        return None, diag

    cutoff = newest - pick_window
    valid = [row for row in valid if row["epoch"] >= cutoff]

    # Build the regional station inventory ONLY from P candidates that remain
    # inside this rolling time window. Old picks must not inflate the station
    # denominator or make a current event impossible to associate.
    p_station_rows = {}
    for row in valid:
        if row["phase"] != "P":
            continue
        sid = f"{row['network']}.{row['station']}"
        current = p_station_rows.get(sid)
        if current is None or row["epoch"] > current["epoch"]:
            p_station_rows[sid] = row
    diag["candidateStations"] = len(p_station_rows)
    if len(p_station_rows) < min_stations:
        diag["requiredStations"] = min_stations
        diag["message"] = f"PyOcto: {len(p_station_rows)} estaciones P dentro de los últimos {pick_window:.0f} s; se requieren {min_stations}."
        return None, diag

    # De-duplicate near-identical STA/LTA retriggers without discarding later
    # arrivals from the same station. Multiple events inside the rolling window
    # must remain available to PyOcto. Picks within a short burst are collapsed
    # to the strongest trigger (earliest wins ties).
    dedup_seconds = max(2.0, min(15.0, float(os.getenv("PYOCTO_RETRIGGER_DEDUP_SECONDS", "8"))))
    by_station_phase: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in valid:
        key = (row["network"], row["station"], row["phase"])
        by_station_phase.setdefault(key, []).append(row)
    deduplicated: list[dict[str, Any]] = []
    for rows in by_station_phase.values():
        rows.sort(key=lambda item: item["epoch"])
        burst: list[dict[str, Any]] = []
        for row in rows:
            if burst and row["epoch"] - burst[0]["epoch"] > dedup_seconds:
                deduplicated.append(max(
                    burst,
                    key=lambda item: (float(item.get("candidateRatio", 0.0)), -float(item["epoch"])),
                ))
                burst = []
            burst.append(row)
        if burst:
            deduplicated.append(max(
                burst,
                key=lambda item: (float(item.get("candidateRatio", 0.0)), -float(item["epoch"])),
            ))
    valid = sorted(deduplicated, key=lambda item: item["epoch"])

    model = VelocityModel0D(
        p_velocity=p_velocity,
        s_velocity=s_velocity,
        tolerance=velocity_tolerance,
        association_cutoff_distance=radius_km,
    )
    radius_regions = _build_regional_groups(p_station_rows, radius_km, max_regions, min_stations)
    if not radius_regions:
        diag["status"] = "collecting"
        diag["message"] = (
            f"Hay {len(p_station_rows)} estaciones P aptas, pero ninguna agrupación regional contiene "
            f"{min_stations} estaciones dentro de {radius_km:.0f} km."
        )
        return None, diag

    diag["regionsQualified"] = len(radius_regions)
    best: dict[str, Any] | None = None
    failures: list[str] = []
    for region_index, region_station_ids in enumerate(radius_regions, start=1):
        local_station_rows = [p_station_rows[sid] for sid in region_station_ids]
        local_eligible = len(local_station_rows)
        required = max(min_stations, int(math.ceil(local_eligible * 0.30)))
        if local_eligible < required:
            continue
        region_set = set(region_station_ids)
        local_picks = [row for row in valid if f"{row['network']}.{row['station']}" in region_set]
        local_p_count = len({(row["network"], row["station"]) for row in local_picks if row["phase"] == "P"})
        if local_p_count < required:
            continue

        station_df = pd.DataFrame([
            {"id": f"{row['network']}.{row['station']}",
             "latitude": row["latitude"], "longitude": row["longitude"],
             "elevation": row["elevation"]}
            for row in local_station_rows
        ]).drop_duplicates(subset=["id"], keep="last")
        pick_records = []
        for row in local_picks:
            pick_records.append({
                "station": f"{row['network']}.{row['station']}",
                "phase": row["phase"], "time": float(row["epoch"]),
                "network": row["network"], "station_code": row["station"],
                "latitude": float(row["latitude"]), "longitude": float(row["longitude"]),
                "elevation": float(row["elevation"]),
                "candidateRatio": float(row.get("candidateRatio", 0.0)),
                "source": str(row.get("source", "STA/LTA")),
            })
        picks_df = pd.DataFrame(pick_records)
        if picks_df.empty:
            continue
        # Seismicity in Chile commonly lies offshore to the west of the station
        # line.  The search box is therefore intentionally asymmetric.
        min_lat = max(-60.0, min(row["latitude"] for row in local_station_rows) - 1.8)
        max_lat = min(-12.0, max(row["latitude"] for row in local_station_rows) + 1.8)
        min_lon = max(-120.0, min(row["longitude"] for row in local_station_rows) - 3.0)
        max_lon = min(-55.0, max(row["longitude"] for row in local_station_rows) + 1.5)
        # PyOcto uses a local Transverse Mercator projection. Keep both axes
        # within its documented 15-degree warning boundary; otherwise skip the
        # region rather than silently associating with a distorted geometry.
        if (max_lat - min_lat) > 15.0 or (max_lon - min_lon) > 15.0:
            failures.append(f"región {region_index}: extensión >15°; se evita una proyección local imprecisa")
            continue
        try:
            associator = OctoAssociator.from_area(
                lat=(min_lat, max_lat), lon=(min_lon, max_lon), zlim=(0.0, max_depth_km),
                velocity_model=model, time_before=300.0,
                min_node_size=20.0, min_node_size_location=10.0,
                pick_match_tolerance=pick_match_tolerance,
                min_interevent_time=3.0,
                n_picks=required, n_p_picks=required,
                n_s_picks=0, n_p_and_s_picks=0,
                refinement_iterations=2, time_slicing=300.0,
                location_split_depth=4, location_split_return=2,
                min_pick_fraction=0.0, n_threads=1,
                queue_memory_protection_dfs_size=80000,
            )
            associator.transform_stations(station_df)
            events_df, assignments_df = associator.associate(picks_df, station_df)
            if events_df is None or events_df.empty or assignments_df is None or assignments_df.empty:
                failures.append(f"región {region_index}: sin evento asociado")
                diag["regionsTried"] += 1
                continue
            events_df = associator.transform_events(events_df)
            diag["regionsTried"] += 1
            for _, event_row in events_df.iterrows():
                event_idx = event_row.get("idx")
                assigned = assignments_df[assignments_df["event_idx"] == event_idx]
                if assigned.empty:
                    continue
                assigned_p = assigned[assigned["phase"].astype(str).str.upper() == "P"]
                p_unique = assigned_p["station"].astype(str).nunique()
                if int(p_unique) < required:
                    continue
                p_support_ratio = float(p_unique) / max(1, local_eligible)
                if p_support_ratio < 0.30:
                    continue
                residuals = pd.to_numeric(assigned.get("residual"), errors="coerce").dropna()
                if len(residuals) < required:
                    continue
                residual_rms = float((residuals.pow(2).mean()) ** 0.5)
                if not math.isfinite(residual_rms) or residual_rms > max(6.0, pick_match_tolerance * 1.25):
                    continue
                latitude = float(event_row.get("latitude"))
                longitude = float(event_row.get("longitude"))
                event_epoch = float(event_row.get("time"))
                depth = float(event_row.get("depth", math.nan))
                if not (-57.0 <= latitude <= -15.0 and -112.0 <= longitude <= -65.0):
                    continue
                if not math.isfinite(event_epoch) or event_epoch > newest + 2.0 or event_epoch < newest - pick_window - 240.0:
                    continue
                output_picks = []
                seen_phase_station: set[tuple[str, str, str]] = set()
                for _, assignment in assigned.iterrows():
                    sid = str(assignment.get("station", ""))
                    phase = str(assignment.get("phase", "")).upper()
                    key = (sid, phase, str(assignment.get("time")))
                    if key in seen_phase_station:
                        continue
                    seen_phase_station.add(key)
                    output_picks.append({
                        "network": str(assignment.get("network", sid.split(".", 1)[0])),
                        "station": str(assignment.get("station_code", sid.split(".", 1)[-1])),
                        "latitude": float(assignment.get("latitude")),
                        "longitude": float(assignment.get("longitude")),
                        "elevation": float(assignment.get("elevation", 0.0)),
                        "phase": phase,
                        "time": datetime.fromtimestamp(float(assignment.get("time")), timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                        "source": str(assignment.get("source", "STA/LTA")),
                        "candidateRatio": float(assignment.get("candidateRatio", 0.0) or 0.0),
                        "associationResidualSeconds": float(assignment.get("residual", 0.0) or 0.0),
                    })
                if len({(r["network"], r["station"]) for r in output_picks if r["phase"] == "P"}) < required:
                    continue
                association = {
                    "picks": output_picks,
                    "latitudeSeed": round(latitude, 4),
                    "longitudeSeed": round(longitude, 4),
                    "originTimeSeed": datetime.fromtimestamp(event_epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "depthSeed": round(depth, 2) if math.isfinite(depth) else 10.0,
                    "velocityKmS": p_velocity,
                    "originSpreadRmsSeconds": round(residual_rms, 3),
                    # Share the exact acceptance threshold with the application
                    # that converts this seed into a preliminary event.
                    "maxResidualRmsSeconds": round(max(6.0, pick_match_tolerance * 1.25), 3),
                    "originSpreadMadSeconds": round(float((residuals - residuals.median()).abs().median()), 3),
                    "stations": int(p_unique),
                    "eligibleStations": local_eligible,
                    "requiredStations": required,
                    "supportRatio": round(p_support_ratio, 3),
                    "method": f"PyOcto {_version('pyocto') or '0.2.2'} · asociación 4D regional · TauP iasp91 pendiente",
                    "engine": "pyocto",
                    "region": {"latitude": [min_lat, max_lat], "longitude": [min_lon, max_lon], "stations": local_eligible},
                }
                quality = (int(p_unique), -residual_rms, p_support_ratio, event_epoch)
                if best is None or quality > best["quality"]:
                    best = {"association": association, "quality": quality}
        except Exception as exc:
            failures.append(f"región {region_index}: {str(exc)[:140]}")
            diag["regionsTried"] += 1

    if best:
        result = best["association"]
        diag.update({
            "status": "associated", "stations": result["stations"],
            "requiredStations": result["requiredStations"],
            "rmsSeconds": result["originSpreadRmsSeconds"],
            "supportRatio": result["supportRatio"],
            "latitude": result["latitudeSeed"], "longitude": result["longitudeSeed"],
            "message": (
                f"PyOcto asoció {result['stations']}/{result['eligibleStations']} estaciones "
                f"en una región; RMS de residuales {result['originSpreadRmsSeconds']:.2f} s."
            ),
        })
        return result, diag

    diag.update({
        "status": "no_association",
        "requiredStations": min_stations,
        "failures": failures[:6],
        "message": "PyOcto no encontró una asociación que superara los controles regionales. " +
                   ("; ".join(failures[:3]) if failures else "No hubo suficientes picks en ninguna región."),
    })
    return None, diag
