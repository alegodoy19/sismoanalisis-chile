"""Regression tests for the v1.7 preliminary-location and magnitude hand-off."""
from datetime import datetime, timedelta, timezone

from app import _AutoNetworkAssociator, _solution_from_p_grid_association


def _pyocto_association(rms=6.2):
    origin = datetime(2026, 12, 8, 8, 0, 0, tzinfo=timezone.utc)
    stations = [
        ("C1", "STA01", -33.0, -71.0),
        ("C1", "STA02", -34.0, -72.0),
        ("C1", "STA03", -32.0, -73.0),
        ("C1", "STA04", -35.0, -74.0),
        ("C1", "STA05", -31.0, -71.5),
        ("C1", "STA06", -36.0, -73.5),
    ]
    picks = []
    for i, (network, station, lat, lon) in enumerate(stations):
        picks.append({
            "network": network, "station": station, "latitude": lat, "longitude": lon,
            "elevation": 100.0, "phase": "P",
            "time": (origin + timedelta(seconds=8 + i * 0.2)).isoformat().replace("+00:00", "Z"),
        })
    return {
        "picks": picks, "latitudeSeed": -33.5, "longitudeSeed": -72.5,
        "originTimeSeed": origin.isoformat().replace("+00:00", "Z"),
        "originSpreadRmsSeconds": rms, "maxResidualRmsSeconds": 6.25,
        "stations": 6, "eligibleStations": 20, "requiredStations": 6,
        "supportRatio": 0.3, "engine": "pyocto", "method": "PyOcto 0.2.2 regression",
    }


def test_pyocto_adapter_uses_same_rms_limit_as_pyocto_engine():
    association = _pyocto_association(rms=6.2)
    solution = _solution_from_p_grid_association(association)
    assert solution is not None
    assert solution["latitude"] == -33.5
    assert solution["longitude"] == -72.5
    assert solution["depthConstrained"] is True
    assert solution["depthKm"] == 10.0
    assert "preliminarySolutionError" not in association


def test_preliminary_epicentre_starts_magnitude_callback_without_tau_p_refinement():
    emitted = []
    magnitude_jobs = []
    associator = _AutoNetworkAssociator(
        emitted.append, min_stations=6, max_stations=32,
        magnitude_callback=magnitude_jobs.append,
    )
    association = _pyocto_association(rms=6.2)

    event_id = associator._publish_preliminary_grid_event(association)

    assert event_id
    assert len(associator.events) == 1
    event = associator.events[0]
    assert event["solution"]["latitude"] == -33.5
    assert event["magnitude"]["status"] == "processing"
    assert len(magnitude_jobs) == 1
    assert magnitude_jobs[0]["id"] == event_id
    assert any(item["type"] == "event" for item in emitted)


def test_candidate_gets_terminal_location_reason_and_no_false_pending_magnitude():
    emitted = []
    associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=16)
    picks = [
        {"network": "C1", "station": f"S{i}", "latitude": -33.0 + i * 0.2,
         "longitude": -72.0 - i * 0.2, "phase": "P",
         "time": f"2026-12-08T08:00:{i:02d}Z", "candidateRatio": 4.0}
        for i in range(6)
    ]
    associator._publish_network_candidate(picks, picks)
    diagnostic = {"status": "localization_exception", "message": "TauP falló: prueba controlada"}
    updated = associator._update_unlocated_candidate(picks, diagnostic, terminal=True)

    assert updated is not None
    assert updated["status"] == "location_failed"
    assert updated["locationAttempt"]["terminal"] is True
    assert updated["magnitude"]["status"] == "not_calculated"
    assert "no se obtuvo una localización" in updated["magnitude"]["message"].lower()
    assert any(item["type"] == "candidate" and item["candidate"]["status"] == "location_failed" for item in emitted)


def test_unexpected_locator_worker_exception_finishes_candidate_state():
    emitted = []
    associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=16)
    valid_picks = [
        {"network": "C1", "station": f"S{i}", "latitude": -33.0 + i * 0.2,
         "longitude": -72.0 - i * 0.2, "phase": "P",
         "time": f"2026-12-08T08:01:{i:02d}Z", "candidateRatio": 4.0}
        for i in range(6)
    ]
    associator._publish_network_candidate(valid_picks, valid_picks)
    # Missing coordinate keys fail while constructing PickInput, outside the
    # inner TauP try/except. The outer worker guard must still close the state.
    malformed = [{k: v for k, v in row.items() if k not in {"latitude", "longitude"}}
                 for row in valid_picks]
    associator._solve_lock.acquire()
    associator._solve_cluster(malformed, station_count=6)

    candidate = associator.events[0]
    assert candidate["status"] == "location_failed"
    assert candidate["locationAttempt"]["status"] == "localization_exception"
    assert candidate["locationAttempt"]["terminal"] is True
    assert "KeyError" in candidate["locationAttempt"]["message"]
