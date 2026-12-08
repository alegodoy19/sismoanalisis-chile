"""Experimental magnitude estimators for SismoAnálisis Chile.

The CSN article describes the processing principles, but does not publish a
Chile-specific local-magnitude attenuation curve or Brune inversion settings.
For that reason ML below uses the classic Bakun & Joyner (1984) distance term
whose formulation is also documented by ObsPy, and Mw uses a transparent Brune omega-square spectral
fit with explicit assumptions. Both products are research estimates, not CSN
magnitudes. Regional calibration is still required.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

WOOD_ANDERSON = {
    "poles": [-6.283 + 4.7124j, -6.283 - 4.7124j],
    "zeros": [0j],
    "gain": 1.0,
    "sensitivity": 2080.0,
}

BRUNE_DEFAULTS = {
    "densityKgM3": 2700.0,
    "shearVelocityMS": 3500.0,
    "qs": 300.0,
    "radiationCoefficient": 0.55,
    "freeSurfaceFactor": 2.0,
}


def select_magnitude_branch(ml_value: float, threshold: float = 4.5) -> str:
    """Operational magnitude switch: ML below threshold, Brune Mw at/above it.

    The 4.5 boundary is a user-selected application rule, not a threshold
    published by the CSN article.
    """
    value = float(ml_value)
    if not math.isfinite(value):
        raise ValueError("La ML preliminar debe ser finita para elegir el método.")
    return "ML" if value < float(threshold) else "Mw"




def select_preferred_magnitude(ml_value: float | None, mw_value: float | None = None,
                                mww_value: float | None = None, threshold: float = 4.5,
                                large_event_limit: float = 6.5) -> str | None:
    """Choose a display preference without conflating magnitude methods.

    A matched CSN W-phase Mww takes precedence. Below the user-selected 4.5
    threshold ML is preferred. Between 4.5 and 6.5, experimental Brune Mw may
    be shown as fallback. At/above 6.5, a Brune estimate is diagnostic only;
    absent a published Mww, no preferred value is forced.
    """
    def valid(value):
        try:
            number = float(value)
            return number if math.isfinite(number) else None
        except (TypeError, ValueError):
            return None

    if valid(mww_value) is not None:
        return "Mww"
    ml = valid(ml_value)
    mw = valid(mw_value)
    if ml is None:
        return None
    if ml < float(threshold):
        return "ML"
    if ml < float(large_event_limit) and mw is not None:
        return "Mw"
    return None


def _safe_log10(value: float) -> float:
    return math.log10(max(float(value), 1e-30))


def wood_anderson_measurement(trace, phase_windows: list[tuple[float, float]]) -> dict[str, Any]:
    """Return a Wood-Anderson amplitude plus explicit diagnostics.

    Input must be response-corrected ground velocity in m/s. The canonical
    one-zero Wood-Anderson transfer function converts velocity to simulated
    instrument displacement; output amplitudes are reported in millimetres.
    """
    try:
        from obspy import UTCDateTime
        wa = trace.copy()
        wa.detrend("demean")
        wa.detrend("linear")
        wa.taper(max_percentage=0.04, type="cosine")
        wa.simulate(paz_simulate=WOOD_ANDERSON, water_level=60, zero_mean=True, taper=False)
        amplitudes: list[dict[str, Any]] = []
        for start_ts, end_ts in phase_windows:
            if end_ts <= start_ts:
                continue
            segment = wa.copy()
            segment.trim(starttime=UTCDateTime(start_ts), endtime=UTCDateTime(end_ts),
                         pad=False, nearest_sample=False)
            data = np.asarray(segment.data, dtype=np.float64)
            if data.size < 8 or not np.all(np.isfinite(data)):
                continue
            data = data - float(np.mean(data))
            # Peak-to-peak/2 is more robust to a small residual offset than max(abs()).
            amplitude_mm = float((np.max(data) - np.min(data)) * 0.5 * 1000.0)
            if math.isfinite(amplitude_mm) and amplitude_mm > 0:
                amplitudes.append({"start": float(start_ts), "end": float(end_ts),
                                   "amplitudeMm": amplitude_mm, "measurement": "half_peak_to_peak_zero_to_peak"})
        if not amplitudes:
            return {"amplitudeMm": None, "status": "no_phase_window_samples",
                    "message": "La traza corregida no contiene suficientes muestras en las ventanas P/S."}
        strongest = max(amplitudes, key=lambda item: item["amplitudeMm"])
        return {"amplitudeMm": strongest["amplitudeMm"], "status": "ok",
                "windowAmplitudes": amplitudes, "channel": str(trace.stats.channel),
                "units": "mm", "measurement": strongest.get("measurement", "half_peak_to_peak_zero_to_peak")}
    except Exception as exc:
        return {"amplitudeMm": None, "status": "wood_anderson_error",
                "message": str(exc)[:180], "channel": str(getattr(trace.stats, "channel", ""))}


def wood_anderson_amplitude_mm(trace, phase_windows: list[tuple[float, float]]) -> float | None:
    """Compatibility wrapper returning only the measured amplitude in mm."""
    return wood_anderson_measurement(trace, phase_windows).get("amplitudeMm")


def magnitude_diagnostic_single_station(amplitude_mm: float, epicentral_distance_km: float,
                                        hypocentral_distance_km: float) -> dict[str, Any]:
    """Return a one-station ML diagnostic without promoting it to network ML."""
    try:
        amp = float(amplitude_mm)
        de = float(epicentral_distance_km)
        rh = float(hypocentral_distance_km)
        if not all(math.isfinite(v) for v in (amp, de, rh)) or amp <= 0 or not (0 < de < 600 and rh > 0):
            raise ValueError("Amplitud o distancia fuera del dominio ML.")
        station_ml = math.log10(amp) + math.log10(rh / 100.0) + 0.00301 * (rh - 100.0) + 3.0
        return {"value": round(station_ml, 2), "status": "single_station_diagnostic",
                "confidence": "muy baja · una estación; no es magnitud de red",
                "amplitudeMm": amp, "epicentralDistanceKm": de, "hypocentralDistanceKm": rh,
                "warning": "Diagnóstico de una sola estación. No se presenta como magnitud de evento ni como ML de red."}
    except Exception as exc:
        return {"value": None, "status": "unavailable", "message": str(exc)[:160]}


def estimate_ml(amplitude_rows: list[dict[str, Any]], minimum_stations: int = 2) -> dict[str, Any]:
    """Estimate ML using WA amplitude and a generic Bakun-Joyner correction.

    For each station, use one maximum P/S WA zero-to-peak amplitude in mm.
    Keep stations with epicentral distance under 600 km; use hypocentral
    distance in the Bakun-Joyner attenuation correction. Apply:
        ML_i = log10(A_WA_mm) + log10(R/100) + 0.00301(R-100) + 3

    The 100-km reference is consistent with the CSN article (M0 = 0.001 mm).
    The 0.00301 coefficient is Bakun & Joyner's central-California relation,
    not a Chile-specific attenuation calibration.
    """
    valid = []
    for row in amplitude_rows:
        try:
            amp = float(row["amplitudeMm"])
            distance = float(row["hypocentralDistanceKm"])
            # The CSN article uses the <600 km near-station selection. The
            # attenuation term below is the Bakun-Joyner central-California
            # relation and uses hypocentral distance R; it is not Chile-calibrated.
            cutoff_distance = float(row.get("epicentralDistanceKm", distance))
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(amp) and math.isfinite(distance) and math.isfinite(cutoff_distance)
                and amp > 0 and 0 < distance < 1000 and 0 < cutoff_distance < 600):
            continue
        correction = math.log10(distance / 100.0) + 0.00301 * (distance - 100.0) + 3.0
        ml = math.log10(amp) + correction
        if math.isfinite(ml):
            valid.append({**row, "stationML": ml, "distanceCorrection": correction})

    minimum_stations = max(2, min(3, int(minimum_stations)))
    if len(valid) < minimum_stations:
        return {
            "value": None,
            "status": "insufficient_stations",
            "stationsUsed": len(valid),
            "minimumStations": minimum_stations,
            "stations": valid,
            "message": f"ML requiere al menos {minimum_stations} estaciones con respuesta instrumental y amplitud Wood–Anderson válida a menos de 600 km.",
        }

    # CSN's description averages corrected amplitudes, rather than averaging
    # station magnitudes. Reverse the logarithm to retain that convention.
    corrected_amplitudes = [10 ** (row["stationML"] - 3.0) for row in valid]
    mean_corrected = float(np.mean(corrected_amplitudes))
    ml_value = _safe_log10(mean_corrected) + 3.0
    per_station = [float(row["stationML"]) for row in valid]
    scatter = float(np.std(per_station, ddof=1)) if len(per_station) > 1 else None
    low_confidence = len(valid) == 2
    return {
        "value": round(ml_value, 2),
        "status": "preliminary_low_confidence" if low_confidence else "experimental",
        "confidence": "baja · 2 estaciones" if low_confidence else "provisional · 3 o más estaciones",
        "minimumStations": minimum_stations,
        "stationsUsed": len(valid),
        "stations": valid,
        "meanCorrectedAmplitudeMm": mean_corrected,
        "stationScatter": round(scatter, 2) if scatter is not None else None,
        "formula": "ML = log10(A_WA) + log10(R/100) + 0.00301(R−100) + 3",
        "amplitudeUnits": "mm",
        "distanceUnits": "km",
        "distanceCorrection": "Bakun & Joyner (1984), central California; no calibrada para Chile",
        "warning": ("Estimación preliminar de baja confianza basada en solo dos estaciones. " if low_confidence else "Estimación experimental. ") +
                   "El artículo del CSN establece la simulación Wood-Anderson (T0=0,8 s), la referencia 0,001 mm a 100 km, estaciones a <600 km y promedio de amplitudes P/S. La corrección 0,00301 km−1 no es una calibración regional chilena.",
    }


def _fft_displacement_spectrum(data: np.ndarray, sample_rate: float) -> tuple[np.ndarray, np.ndarray]:
    values = np.asarray(data, dtype=np.float64)
    if values.size < 64:
        raise ValueError("Ventana espectral demasiado corta")
    # Remove offset and linear drift before the FFT. Correct the Hann taper by
    # its coherent gain so the low-frequency displacement level is not halved.
    x = np.arange(values.size, dtype=np.float64)
    slope, intercept = np.polyfit(x, values, 1)
    values = values - (slope * x + intercept)
    taper = np.hanning(values.size)
    dt = 1.0 / sample_rate
    coherent_gain = max(float(np.mean(taper)), 1e-12)
    # One-sided amplitude spectrum: double positive-frequency bins except DC
    # and (for even-length windows) the Nyquist bin. This convention is used
    # consistently for signal and pre-event noise spectra.
    spec = np.abs(np.fft.rfft(values * taper)) * dt / coherent_gain
    if values.size % 2 == 0:
        # Exclude DC and the Nyquist bin.
        spec[1:-1] *= 2.0
    else:
        # Odd-length rFFT has no Nyquist bin; double every non-zero bin.
        spec[1:] *= 2.0
    freq = np.fft.rfftfreq(values.size, dt)
    return freq, spec


def _log_spectral_bins(freq: np.ndarray, signal: np.ndarray, noise: np.ndarray,
                       sample_rate: float, distance_km: float, params: dict[str, float]):
    nyquist = sample_rate / 2.0
    fmin = max(0.25, 2.0 / max(1.0, len(signal) / sample_rate))
    fmax = min(10.0, nyquist * 0.72)
    valid = (freq >= fmin) & (freq <= fmax) & np.isfinite(signal) & np.isfinite(noise)
    freq, signal, noise = freq[valid], signal[valid], noise[valid]
    if freq.size < 14:
        raise ValueError("Rango de frecuencias insuficiente para ajustar Brune")
    floor = max(float(np.max(noise)) * 1e-4, 1e-20)
    signal = np.maximum(signal - noise, floor)
    snr = signal / np.maximum(noise, floor)

    # Smooth noisy FFT samples into logarithmically spaced bins.
    edges = np.geomspace(float(freq.min()), float(freq.max()), 26)
    f_bins, a_bins, snr_bins = [], [], []
    for lo, hi in zip(edges[:-1], edges[1:]):
        mask = (freq >= lo) & (freq < hi)
        if int(mask.sum()) < 1:
            continue
        f_bins.append(float(np.median(freq[mask])))
        a_bins.append(float(np.median(signal[mask])))
        snr_bins.append(float(np.median(snr[mask])))
    f_bins = np.asarray(f_bins, dtype=float)
    a_bins = np.asarray(a_bins, dtype=float)
    snr_bins = np.asarray(snr_bins, dtype=float)
    keep = snr_bins >= 1.8
    if int(keep.sum()) < 10:
        raise ValueError("Relación señal/ruido insuficiente en el espectro S")
    return f_bins[keep], a_bins[keep], snr_bins[keep]


def estimate_brune_mw(trace_disp, signal_window: tuple[float, float],
                      noise_window: tuple[float, float], distance_km: float,
                      assumptions: dict[str, float] | None = None) -> dict[str, Any] | None:
    """Estimate scalar moment and Mw from a response-corrected S displacement spectrum.

    This is an experimental Brune omega-square source model. The station trace
    must already be in ground displacement (m). It is not a W-phase inversion.
    """
    try:
        from obspy import UTCDateTime
        from scipy.optimize import least_squares

        params = dict(BRUNE_DEFAULTS)
        if assumptions:
            params.update(assumptions)
        rho = float(params["densityKgM3"])
        beta = float(params["shearVelocityMS"])
        qs = float(params["qs"])
        radiation = float(params["radiationCoefficient"])
        free_surface = float(params["freeSurfaceFactor"])
        if not (rho > 0 and beta > 0 and qs > 0 and radiation > 0 and free_surface > 0):
            return None
        if not (20.0 <= float(trace_disp.stats.sampling_rate) and 20.0 <= distance_km <= 800.0):
            return None

        def segment(window):
            tr = trace_disp.copy()
            tr.trim(starttime=UTCDateTime(window[0]), endtime=UTCDateTime(window[1]),
                    pad=False, nearest_sample=False)
            data = np.asarray(tr.data, dtype=np.float64)
            if data.size < int(tr.stats.sampling_rate * 4.0):
                raise ValueError("Ventana S/ruido menor a cuatro segundos")
            return data

        signal_data = segment(signal_window)
        noise_data = segment(noise_window)
        # Equal-length spectra are required for a direct signal/noise comparison.
        n = min(len(signal_data), len(noise_data))
        signal_data = signal_data[:n]
        noise_data = noise_data[:n]
        sr = float(trace_disp.stats.sampling_rate)
        freq_s, spec_s = _fft_displacement_spectrum(signal_data, sr)
        freq_n, spec_n = _fft_displacement_spectrum(noise_data, sr)
        if not np.allclose(freq_s, freq_n):
            spec_n = np.interp(freq_s, freq_n, spec_n)
        freqs, observed, snr = _log_spectral_bins(freq_s, spec_s, spec_n, sr, distance_km, params)
        tstar = (distance_km * 1000.0) / (qs * beta)
        attenuation = np.exp(-np.pi * freqs * tstar)

        def residual(log_params):
            omega0 = 10.0 ** float(log_params[0])
            fc = 10.0 ** float(log_params[1])
            model = omega0 / (1.0 + (freqs / fc) ** 2) * attenuation
            return np.log10(np.maximum(model, 1e-30)) - np.log10(np.maximum(observed, 1e-30))

        low_band = observed[(freqs <= max(1.0, float(np.percentile(freqs, 30))))]
        omega_guess = float(np.median(low_band if low_band.size else observed))
        initial_omega_log = min(-2.0001, max(-17.9999, _safe_log10(omega_guess)))
        fit = least_squares(
            residual,
            x0=np.asarray([initial_omega_log, _safe_log10(2.0)]),
            bounds=(np.asarray([-18.0, _safe_log10(0.25)]), np.asarray([-2.0, _safe_log10(15.0)])),
            loss="soft_l1", f_scale=0.18, max_nfev=180,
        )
        if not fit.success:
            return None
        omega0 = 10.0 ** float(fit.x[0])
        corner_hz = 10.0 ** float(fit.x[1])
        log_rms = float(np.sqrt(np.mean(np.square(residual(fit.x)))))
        if not math.isfinite(log_rms) or log_rms > 0.55:
            return None

        # Far-field S displacement spectral level of a Brune source:
        # Omega0 = (Rtheta * free-surface * M0)/(4*pi*rho*beta^3*R)
        radius_m = distance_km * 1000.0
        m0_nm = (4.0 * math.pi * rho * beta**3 * radius_m * omega0) / (radiation * free_surface)
        if not math.isfinite(m0_nm) or m0_nm <= 0:
            return None
        m0_dyn_cm = m0_nm * 1e7
        mw = (2.0 / 3.0) * math.log10(m0_dyn_cm) - 10.7
        if not math.isfinite(mw) or not (1.5 <= mw <= 9.5):
            return None
        return {
            "mw": float(mw),
            "momentNm": float(m0_nm),
            "omega0MSeconds": float(omega0),
            "cornerFrequencyHz": float(corner_hz),
            "spectralLogRms": float(log_rms),
            "medianSnr": float(np.median(snr)),
            "distanceKm": float(distance_km),
            "assumptions": params,
        }
    except Exception:
        return None


def aggregate_brune_results(rows: list[dict[str, Any]], minimum_stations: int = 2) -> dict[str, Any]:
    valid = [r for r in rows if r and math.isfinite(float(r.get("momentNm", math.nan))) and float(r["momentNm"]) > 0]
    minimum_stations = max(2, min(3, int(minimum_stations)))
    if len(valid) < minimum_stations:
        return {
            "value": None,
            "status": "insufficient_stations",
            "stationsUsed": len(valid),
            "minimumStations": minimum_stations,
            "stations": valid,
            "message": f"Mw espectral Brune requiere al menos {minimum_stations} estaciones con respuesta válida y espectro S con SNR suficiente.",
        }
    moments = np.asarray([float(row["momentNm"]) for row in valid], dtype=float)
    median_moment = float(np.median(moments))
    mw = (2.0 / 3.0) * math.log10(median_moment * 1e7) - 10.7
    station_mws = [float(row["mw"]) for row in valid]
    scatter = float(np.std(station_mws, ddof=1)) if len(station_mws) > 1 else None
    low_confidence = len(valid) == 2
    status = "preliminary_low_confidence" if low_confidence else "experimental"
    warning = ("Mw Brune preliminar de baja confianza con dos estaciones. " if low_confidence else "") + "Mw espectral Brune experimental; usa parámetros de propagación y fuente asumidos. No es una solución W-phase ni una magnitud oficial del CSN."
    if mw >= 6.5:
        status = "large_event_review"
        warning += " Para eventos grandes se recomienda una inversión de fase W (Mww) o inversión de tensor de momento; esta estimación Brune no debe considerarse definitiva."
    return {
        "value": round(float(mw), 2),
        "status": status,
        "stationsUsed": len(valid),
        "confidence": "baja · 2 estaciones" if low_confidence else "provisional · 3 o más estaciones",
        "stations": valid,
        "momentNmMedian": median_moment,
        "stationScatter": round(scatter, 2) if scatter is not None else None,
        "method": "Brune omega-square spectral fit",
        "formula": "Mw = (2/3) log10(M0[dyn·cm]) − 10.7",
        "assumptions": BRUNE_DEFAULTS,
        "warning": warning,
    }
