"""Synthetic integration checks for location and the response-corrected magnitude path.

These tests exercise the application wiring with synthetic arrivals and a tiny
ObsPy-compatible test double. They do not claim calibration against real CSN data.
"""
from __future__ import annotations

import queue
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np

from app import (
    PickInput,
    _AutoNetworkAssociator,
    _AutomaticMonitorWorker,
    _haversine_km,
    locate_solution,
)


class LocationIntegrationTests(unittest.TestCase):
    def _make_picks(self, source, depth, stations, include_s=False):
        origin = datetime(2026, 12, 7, 20, 0, 0, tzinfo=timezone.utc)
        rows = []
        for index, (network, station, lat, lon) in enumerate(stations):
            distance = _haversine_km(source[0], source[1], lat, lon)
            path = (distance * distance + depth * depth) ** 0.5
            p_seconds = path / 6.0
            rows.append(PickInput(
                network=network, station=station, latitude=lat, longitude=lon,
                phase="P", time=(origin + timedelta(seconds=p_seconds)).isoformat(),
                source="auto", confirmed=True,
            ))
            if include_s and index < min(3, len(stations)):
                s_seconds = path / 3.5
                rows.append(PickInput(
                    network=network, station=station, latitude=lat, longitude=lon,
                    phase="S", time=(origin + timedelta(seconds=s_seconds)).isoformat(),
                    source="auto", confirmed=True,
                ))
        return rows, origin

    def test_three_station_p_only_returns_horizontal_location_and_explicit_fixed_depth(self):
        stations = [
            ("C1", "STA1", -33.0, -71.0),
            ("C1", "STA2", -35.0, -72.5),
            ("C1", "STA3", -31.5, -72.8),
        ]
        picks, origin = self._make_picks((-33.4, -73.1), 10.0, stations, include_s=False)
        result = locate_solution(picks, "iasp91")
        self.assertTrue(result["converged"])
        self.assertTrue(result["depthConstrained"])
        self.assertAlmostEqual(result["latitude"], -33.4, delta=0.15)
        self.assertAlmostEqual(result["longitude"], -73.1, delta=0.15)
        self.assertEqual(result["depthKm"], 10.0)
        self.assertEqual(result["usedStations"], 3)

    def test_two_stations_with_p_and_s_on_both_attempt_free_depth(self):
        stations = [
            ("C1", "STA1", -33.0, -71.0),
            ("C1", "STA2", -35.0, -72.5),
        ]
        picks, _ = self._make_picks((-33.4, -73.1), 25.0, stations, include_s=True)
        result = locate_solution(picks, "iasp91")
        self.assertTrue(result["converged"])
        self.assertFalse(result["depthConstrained"])
        self.assertEqual(result["usedStations"], 2)
        self.assertTrue(result["lowConfidence"])
        self.assertAlmostEqual(result["depthKm"], 25.0, delta=2.0)

    def test_two_stations_with_only_one_observed_s_keep_depth_fixed(self):
        stations = [
            ("C1", "STA1", -33.0, -71.0),
            ("C1", "STA2", -35.0, -72.5),
        ]
        picks, _ = self._make_picks((-33.4, -73.1), 10.0, stations, include_s=False)
        picks.append(PickInput(
            network="C1", station="STA1", latitude=-33.0, longitude=-71.0,
            phase="S", time=(datetime.fromisoformat(picks[0].time.replace("Z", "+00:00")) + timedelta(seconds=10)).isoformat(),
            source="auto", confirmed=True,
        ))
        result = locate_solution(picks, "iasp91")
        self.assertTrue(result["depthConstrained"])
        self.assertEqual(result["depthKm"], 10.0)

    def test_one_observed_s_station_does_not_release_depth(self):
        stations = [
            ("C1", "STA1", -33.0, -71.0),
            ("C1", "STA2", -35.0, -72.5),
            ("C1", "STA3", -31.5, -72.8),
        ]
        picks, _ = self._make_picks((-33.4, -73.1), 35.0, stations, include_s=False)
        from datetime import timedelta
        first = picks[0]
        s_time = (datetime.fromisoformat(first.time.replace("Z", "+00:00")) + timedelta(seconds=12)).isoformat()
        picks.append(PickInput(
            network="C1", station="STA1", latitude=-33.0, longitude=-71.0,
            phase="S", time=s_time, source="manual", confirmed=True,
        ))
        result = locate_solution(picks, "iasp91")
        self.assertTrue(result["depthConstrained"])
        self.assertEqual(result["depthKm"], 10.0)
        self.assertIn("al menos tres estaciones", result["depthConstraintReason"])

    def test_three_stations_with_p_and_s_resolve_free_depth(self):
        stations = [
            ("C1", "STA1", -33.0, -71.0),
            ("C1", "STA2", -35.0, -72.5),
            ("C1", "STA3", -31.5, -72.8),
        ]
        picks, _ = self._make_picks((-33.4, -73.1), 35.0, stations, include_s=True)
        result = locate_solution(picks, "iasp91")
        self.assertTrue(result["converged"])
        self.assertFalse(result["depthConstrained"])
        self.assertAlmostEqual(result["latitude"], -33.4, delta=0.2)
        self.assertAlmostEqual(result["longitude"], -73.1, delta=0.2)
        self.assertAlmostEqual(result["depthKm"], 35.0, delta=2.0)

    def test_associator_publishes_three_p_location_and_starts_magnitude_job(self):
        emitted, jobs = [], []
        associator = _AutoNetworkAssociator(
            emitted.append, min_stations=2, max_stations=16, magnitude_callback=jobs.append,
        )
        picks, _ = self._make_picks(
            (-33.4, -73.1), 10.0,
            [("C1", "STA1", -33.0, -71.0), ("C1", "STA2", -35.0, -72.5), ("C1", "STA3", -31.5, -72.8)],
            include_s=False,
        )
        associator._solve_lock.acquire()
        associator._solve_cluster([
            {**pick.model_dump(), "candidateRatio": 5.0}
            for pick in picks
        ], station_count=3)
        self.assertEqual(len(associator.events), 1)
        event = associator.events[0]
        self.assertIn("solution", event)
        self.assertEqual(event["solution"]["usedStations"], 3)
        self.assertTrue(jobs)


class _FakeStats(dict):
    __getattr__ = dict.__getitem__
    __setattr__ = dict.__setitem__


class _FakeTrace:
    def __init__(self, data, header):
        self.data = np.asarray(data, dtype=np.float64)
        self.stats = _FakeStats(header)

    def copy(self):
        return _FakeTrace(self.data.copy(), dict(self.stats))

    def detrend(self, *args, **kwargs):
        return self

    def taper(self, *args, **kwargs):
        return self

    def remove_response(self, *args, **kwargs):
        self.stats["response_output"] = kwargs.get("output")
        return self


class _FakeChannel:
    response = object()


class _FakeStation:
    def __iter__(self):
        return iter([_FakeChannel()])


class _FakeNetwork:
    def __iter__(self):
        return iter([_FakeStation()])


class _FakeInventory:
    def __iter__(self):
        return iter([_FakeNetwork()])

    def select(self, **kwargs):
        return self


class _FakeUTCDateTime(float):
    pass


class MagnitudePathIntegrationTests(unittest.TestCase):
    def _assert_wa_velocity(self, trace):
        self.assertEqual(trace.stats.get("response_output"), "VEL",
                         "Wood-Anderson must receive ground velocity, not displacement.")
        return {"amplitudeMm": 0.001, "windowAmplitudes": [], "measurement": "test"}

    def test_stationxml_get_and_two_station_ml_magnitude_path_completes(self):
        # The real CSN Station service is documented as an HTTP-GET service.
        # This test verifies the code requests StationXML with GET, performs
        # response-corrected channel selection, and stores a two-station ML.
        obspy = types.ModuleType("obspy")
        obspy.__path__ = []
        obspy.Trace = _FakeTrace
        obspy.read_inventory = lambda *args, **kwargs: _FakeInventory()
        obspy.UTCDateTime = _FakeUTCDateTime
        geodetics = types.ModuleType("obspy.geodetics")
        def gps2dist_azimuth(lat1, lon1, lat2, lon2):
            distance = _haversine_km(lat1, lon1, lat2, lon2) * 1000.0
            return distance, 90.0, 270.0
        geodetics.gps2dist_azimuth = gps2dist_azimuth
        taup_module = types.ModuleType("obspy.taup")
        class FakeTauP:
            def __init__(self, model):
                pass
            def get_travel_times(self, **kwargs):
                return []
        taup_module.TauPyModel = FakeTauP

        start = datetime(2026, 12, 7, 20, 0, 0, tzinfo=timezone.utc) - timedelta(seconds=300)
        origin = datetime(2026, 12, 7, 20, 0, 0, tzinfo=timezone.utc)
        stations = {
            ("C1", "STA1"): {"latitude": -33.0, "longitude": -71.0, "elevation": 100},
            ("C1", "STA2"): {"latitude": -34.0, "longitude": -72.0, "elevation": 100},
        }
        event_picks = []
        buffers = {}
        for (network, station), meta in stations.items():
            for channel in ("HHN", "HHE", "HHZ"):
                key = (network, station, "00", channel)
                buffers[key] = {
                    "data": np.sin(np.linspace(0, 80, 30000)).astype(np.float32),
                    "start": start,
                    "sr": 100.0,
                }
            distance = _haversine_km(-33.4, -72.5, meta["latitude"], meta["longitude"])
            p_time = origin + timedelta(seconds=distance / 6.0)
            s_time = origin + timedelta(seconds=distance / 3.5)
            event_picks.extend([
                {"network": network, "station": station, **meta, "phase": "P", "time": p_time.isoformat(), "score": 0.9},
                {"network": network, "station": station, **meta, "phase": "S", "time": s_time.isoformat(), "score": 0.9},
            ])

        worker = _AutomaticMonitorWorker(queue.Queue(), min_stations=2, max_stations=16)
        worker.station_map = stations
        worker.buffers = buffers
        worker.associator.events = [{"id": "EV-TEST", "solution": {
            "latitude": -33.4, "longitude": -72.5, "depthKm": 10.0,
            "originTime": origin.isoformat(), "rmsSeconds": 0.5,
        }, "picks": event_picks}]

        class Response:
            status_code = 200
            content = b"<FDSNStationXML/>"
            text = ""
        get_calls = []
        class HttpStub:
            def get(self, url, params=None, timeout=None):
                get_calls.append((url, params, timeout))
                return Response()

        with patch.dict(sys.modules, {
            "obspy": obspy, "obspy.geodetics": geodetics, "obspy.taup": taup_module,
        }), patch("app.HTTP", HttpStub()), patch("app.lookup_csn_mww", return_value={"value": None, "status": "not_found"}), patch(
            "magnitude.wood_anderson_measurement",
            side_effect=lambda trace, windows: self._assert_wa_velocity(trace),
        ):
            result = worker._calculate_event_magnitude(worker.associator.events[0])

        self.assertEqual(len(get_calls), 2)
        self.assertTrue(all(call[1].get("level") == "response" for call in get_calls))
        self.assertTrue(all(call[1].get("channel") == "*" for call in get_calls))
        self.assertEqual(result["ML"]["stationsUsed"], 2)
        self.assertIsNotNone(result["ML"]["value"])
        self.assertEqual(result["preferred"], "ML")
        self.assertTrue(all(row["channelsVelocityCorrected"] == 3 for row in result["stationDetails"]))
        self.assertTrue(all(row["channelsDisplacementCorrected"] == 3 for row in result["stationDetails"]))
        self.assertEqual(result["diagnostics"]["velocityCorrectedChannels"], 6)
        self.assertEqual(result["diagnostics"]["displacementCorrectedChannels"], 6)


    def test_brune_receives_displacement_response_not_velocity(self):
        # A deliberately large synthetic WA amplitude selects the spectral Mw
        # branch. The Brune estimator must receive a separately corrected DISP
        # trace, never the VEL input used by Wood-Anderson.
        import magnitude as magnitude_module
        obspy = types.ModuleType("obspy")
        obspy.__path__ = []
        obspy.Trace = _FakeTrace
        obspy.read_inventory = lambda *args, **kwargs: _FakeInventory()
        obspy.UTCDateTime = _FakeUTCDateTime
        geodetics = types.ModuleType("obspy.geodetics")
        geodetics.gps2dist_azimuth = lambda lat1, lon1, lat2, lon2: (_haversine_km(lat1, lon1, lat2, lon2) * 1000.0, 90.0, 270.0)
        taup_module = types.ModuleType("obspy.taup")
        class FakeTauP:
            def __init__(self, model): pass
            def get_travel_times(self, **kwargs): return []
        taup_module.TauPyModel = FakeTauP

        start = datetime(2026, 12, 7, 20, 0, 0, tzinfo=timezone.utc) - timedelta(seconds=300)
        origin = datetime(2026, 12, 7, 20, 0, 0, tzinfo=timezone.utc)
        stations = {
            ("C1", "STA1"): {"latitude": -33.0, "longitude": -71.0, "elevation": 100},
            ("C1", "STA2"): {"latitude": -34.0, "longitude": -72.0, "elevation": 100},
        }
        picks, buffers = [], {}
        for (network, station), meta in stations.items():
            for channel in ("HHN", "HHE", "HHZ"):
                buffers[(network, station, "00", channel)] = {
                    "data": np.sin(np.linspace(0, 80, 30000)).astype(np.float32), "start": start, "sr": 100.0,
                }
            distance = _haversine_km(-33.4, -72.5, meta["latitude"], meta["longitude"])
            picks.extend([
                {"network": network, "station": station, **meta, "phase": "P", "time": (origin + timedelta(seconds=distance/6)).isoformat(), "score": 0.9},
                {"network": network, "station": station, **meta, "phase": "S", "time": (origin + timedelta(seconds=distance/3.5)).isoformat(), "score": 0.9},
            ])

        worker = _AutomaticMonitorWorker(queue.Queue(), min_stations=2, max_stations=16)
        worker.station_map = stations
        worker.buffers = buffers
        event = {"id": "EV-BRUNE", "solution": {"latitude": -33.4, "longitude": -72.5,
                 "depthKm": 10.0, "originTime": origin.isoformat(), "rmsSeconds": 0.5}, "picks": picks}
        worker.associator.events = [event]

        class Response:
            status_code = 200
            content = b"<FDSNStationXML/>"
            text = ""
        class HttpStub:
            def get(self, url, params=None, timeout=None): return Response()

        brune_outputs = []
        def fake_brune(trace, **kwargs):
            brune_outputs.append(trace.stats.get("response_output"))
            moment_nm = 10 ** ((5.1 + 10.7) * 1.5) / 1e7
            return {"mw": 5.1, "momentNm": moment_nm, "spectralLogRms": 0.1}

        with patch.dict(sys.modules, {"obspy": obspy, "obspy.geodetics": geodetics, "obspy.taup": taup_module}), \
             patch("app.HTTP", HttpStub()), \
             patch("app.lookup_csn_mww", return_value={"value": None, "status": "not_found"}), \
             patch("magnitude.wood_anderson_measurement", return_value={"amplitudeMm": 100.0, "windowAmplitudes": [], "measurement": "test"}), \
             patch("app.estimate_brune_mw", side_effect=fake_brune):
            result = worker._calculate_event_magnitude(event)

        self.assertEqual(result["ML"]["stationsUsed"], 2)
        self.assertGreaterEqual(len(brune_outputs), 2)
        self.assertTrue(all(output == "DISP" for output in brune_outputs))
        self.assertEqual(result["preferred"], "Mw")

if __name__ == "__main__":
    unittest.main(verbosity=2)
