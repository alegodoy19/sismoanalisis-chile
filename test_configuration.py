"""Focused regression tests for station discovery settings and live detection wiring."""
from __future__ import annotations

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np

from app import (
    DEFAULT_MONITOR_SETTINGS,
    _even_station_sample,
    _parse_station_text_inventory,
    _AutoNetworkAssociator,
    _AutomaticMonitorWorker,
    _seedlink_selectors,
    _next_fdsn_adaptive_delay,
    _predict_s_arrival_epoch,
    detect_recent_candidate,
    merge_waveform_buffer,
    normalize_monitor_settings,
    monitor_config,
)


class MonitorConfigurationTests(unittest.TestCase):
    def test_defaults_are_chile_wide_and_magnitude_threshold_is_operational(self):
        cfg = normalize_monitor_settings({})
        self.assertEqual(cfg["region"]["minlatitude"], -60.0)
        self.assertEqual(cfg["magnitudeSwitchThreshold"], 4.5)
        self.assertEqual(cfg["triggerOn"], 2.2)
        self.assertEqual(cfg["triggerOff"], 1.15)
        self.assertEqual(cfg["minimumCandidateRatio"], 2.2)
        self.assertEqual(cfg["associationWindowSeconds"], 900)
        self.assertEqual(cfg["maximumRmsSeconds"], 2.5)
        self.assertEqual(DEFAULT_MONITOR_SETTINGS["maxFdsnStations"], 24)

    def test_public_monitor_config_advertises_physical_association_thresholds(self):
        cfg = monitor_config()
        self.assertEqual(cfg["defaultMinimumDetectionStations"], 6)
        self.assertEqual(cfg["minimumAllowedDetectionStations"], 5)
        self.assertEqual(cfg["maximumAllowedDetectionStations"], 20)
        self.assertEqual(cfg["minimumAssociationSupportRatio"], 0.30)
        self.assertEqual(cfg["pOriginWindowSeconds"], 12.0)

    def test_custom_thresholds_and_exclusions_are_normalized(self):
        cfg = normalize_monitor_settings({
            "magnitudeSwitchThreshold": "4.8",
            "minimumCandidateRatio": "4.6",
            "excludedStations": ["ci.va01", " CI.VA01 ", "IU.ANMO"],
        })
        self.assertEqual(cfg["magnitudeSwitchThreshold"], 4.8)
        self.assertEqual(cfg["minimumCandidateRatio"], 4.6)
        self.assertEqual(cfg["excludedStations"], ["CI.VA01", "IU.ANMO"])

    def test_rejects_inconsistent_detection_and_fdsn_settings(self):
        with self.assertRaises(ValueError):
            normalize_monitor_settings({"triggerOn": 3.0, "triggerOff": 3.5})
        # Archive lag may legitimately exceed the length of the requested
        # waveform window when the DataSelect archive trails SeedLink.
        cfg = normalize_monitor_settings({"fdsnWindowSeconds": 30, "fdsnDelaySeconds": 35})
        self.assertEqual(cfg["fdsnDelaySeconds"], 35)
        with self.assertRaises(ValueError):
            normalize_monitor_settings({"magnitudeSwitchThreshold": 7.0})


class StationInventoryTests(unittest.TestCase):
    def test_parse_channel_text_and_choose_vertical_horizontal_pair(self):
        sample = "\n".join([
            "#Network|Station|Location|Channel|Latitude|Longitude|Elevation|Depth|Azimuth|Dip|Instrument|Scale|ScaleFreq|ScaleUnits|SampleRate|StartTime|EndTime",
            "CI|VA01|00|HHZ|-33.04|-71.62|120|0|0|-90|Sensor|1|1|M/S|100|2020-01-01T00:00:00|",
            "CI|VA01|00|HHN|-33.04|-71.62|120|0|0|0|Sensor|1|1|M/S|100|2020-01-01T00:00:00|",
            "CI|VA01|00|HHE|-33.04|-71.62|120|0|90|0|Sensor|1|1|M/S|100|2020-01-01T00:00:00|",
        ])
        rows = _parse_station_text_inventory(sample)
        self.assertIn(("CI", "VA01"), rows)
        channels = rows[("CI", "VA01")]["channels"]
        self.assertEqual({c["channel"] for c in channels}, {"HHZ", "HHN", "HHE"})

    def test_mixed_band_vertical_and_horizontals_keep_station_available(self):
        sample = "\n".join([
            "CI|MIX1|00|HHZ|-33.04|-71.62|120|0|0|-90|Sensor|1|1|M/S|100|2020-01-01T00:00:00|",
            "CI|MIX1|00|BHN|-33.04|-71.62|120|0|0|0|Sensor|1|1|M/S|40|2020-01-01T00:00:00|",
            "CI|MIX1|00|BHE|-33.04|-71.62|120|0|90|0|Sensor|1|1|M/S|40|2020-01-01T00:00:00|",
        ])
        rows = _parse_station_text_inventory(sample)
        self.assertIn(("CI", "MIX1"), rows)
        self.assertEqual(rows[("CI", "MIX1")]["selector"], "MIX")
        self.assertEqual({ch["channel"] for ch in rows[("CI", "MIX1")]["channels"]}, {"HHZ", "BHN", "BHE"})

    def test_geographic_sampler_keeps_spatial_spread_and_limit(self):
        stations = [
            {"network": "CI", "station": f"S{i:02d}", "latitude": -18 - i * 2.5,
             "longitude": -70 - (i % 3), "status": "activo" if i < 3 else "sin verificar",
             "latencySeconds": 8.0 if i < 3 else None}
            for i in range(15)
        ]
        selected = _even_station_sample(stations, 6)
        self.assertEqual(len(selected), 6)
        self.assertEqual(len({r["station"] for r in selected}), 6)
        self.assertGreater(max(r["latitude"] for r in selected) - min(r["latitude"] for r in selected), 15)

    def test_station_sampler_uses_live_stations_before_unverified_inventory(self):
        stations = [
            {"network": "CI", "station": f"LIVE{i}", "latitude": -20 - i * 8,
             "longitude": -70 - (i % 2), "status": "activo", "latencySeconds": 5 + i}
            for i in range(4)
        ] + [
            {"network": "CI", "station": f"UNK{i}", "latitude": -22 - i,
             "longitude": -75, "status": "sin verificar", "latencySeconds": None}
            for i in range(6)
        ]
        selected = _even_station_sample(stations, 3)
        self.assertEqual(len(selected), 3)
        self.assertTrue(all(row["status"] == "activo" for row in selected))


class SeedLinkChannelSelectionTests(unittest.TestCase):
    def test_mixed_band_station_uses_valid_exact_channel_selectors(self):
        station = {
            "network": "CI", "station": "MIX1", "selector": "MIX",
            "channels": [
                {"channel": "HHZ"}, {"channel": "BHN"}, {"channel": "BHE"},
            ],
        }
        self.assertEqual(_seedlink_selectors(station), ["HHZ", "BHN", "BHE"])
        self.assertNotIn("MIX", _seedlink_selectors(station))


class SeedLinkWatchdogTests(unittest.TestCase):
    def test_accepted_but_silent_seedlink_connection_fails_over_after_timeout(self):
        import os
        import queue
        from unittest.mock import patch

        class FakeSocket:
            def settimeout(self, value): pass
            def shutdown(self, how): pass
            def close(self): pass
        class FakeConnection:
            def __init__(self): self.socket = FakeSocket()
            def terminate(self): pass
        class FakeClient:
            def __init__(self):
                self.conn = FakeConnection()
                self.capabilities = ["multistation"]
                self.selections = []
            def select_stream(self, network, station, selector):
                self.selections.append((network, station, selector))
            def run(self): pass
        class FakeThread:
            def __init__(self, target, **kwargs): self.target = target
            def start(self): pass
            def is_alive(self): return True
            def join(self, timeout=None): pass
        class FakeProbe:
            def __enter__(self): return self
            def __exit__(self, *args): return False

        client = FakeClient()
        easy = types.ModuleType("obspy.clients.seedlink.easyseedlink")
        easy.create_client = lambda *args, **kwargs: client
        seedlink_pkg = types.ModuleType("obspy.clients.seedlink")
        seedlink_pkg.__path__ = []
        clients_pkg = types.ModuleType("obspy.clients")
        clients_pkg.__path__ = []
        obspy_pkg = types.ModuleType("obspy")
        obspy_pkg.__path__ = []
        worker = _AutomaticMonitorWorker(queue.Queue(), min_stations=2)
        worker.stations = [
            {"network": "CI", "station": "A", "selector": "HH?", "channels": [{"channel": "HHZ"}, {"channel": "HHN"}, {"channel": "HHE"}]},
            {"network": "CI", "station": "B", "selector": "MIX", "channels": [{"channel": "HHZ"}, {"channel": "BHN"}, {"channel": "BHE"}]},
        ]
        # The first monotonic call starts the watchdog; the second simulates an
        # elapsed interval beyond the no-packet deadline without sleeping.
        with patch.dict(sys.modules, {
            "obspy": obspy_pkg,
            "obspy.clients": clients_pkg,
            "obspy.clients.seedlink": seedlink_pkg,
            "obspy.clients.seedlink.easyseedlink": easy,
        }), patch("app.socket.create_connection", return_value=FakeProbe()),              patch("app.threading.Thread", FakeThread),              patch("app.time.monotonic", side_effect=[100.0, 126.0]),              patch.dict(os.environ, {"SEEDLINK_NO_DATA_TIMEOUT_SECONDS": "25"}):
            with self.assertRaisesRegex(RuntimeError, "no entregó ninguna traza"):
                worker._run_seedlink()
        self.assertIn(("CI", "B", "HHZ"), client.selections)
        self.assertIn(("CI", "B", "BHN"), client.selections)
        self.assertNotIn(("CI", "B", "MIX"), client.selections)


class LiveDetectorWiringTests(unittest.TestCase):
    def test_configurable_sta_lta_detects_a_synthetic_recent_onset(self):
        class Stats:
            sampling_rate = 10.0
            starttime = datetime.now(timezone.utc) - timedelta(seconds=100)
            endtime = starttime + timedelta(seconds=100)
            channel = "HHZ"

        class Trace:
            stats = Stats()
            data = np.random.default_rng(2).normal(0, 0.01, 1000)

        # Add a short impulsive arrival with a damped coda at t=80 s.
        idx = 800
        t = np.arange(80) / 10.0
        pulse = 0.65 * np.sin(2 * np.pi * 3.0 * t) * np.exp(-t * 1.1)
        Trace.data[idx:idx + len(pulse)] += pulse
        pick = detect_recent_candidate(
            Trace(), "P", recent_seconds=60, sta_seconds=0.4, lta_seconds=6.0,
            trigger_on=5.0, trigger_off=1.8,
        )
        self.assertIsNotNone(pick)
        self.assertEqual(pick["phase"], "P")
        self.assertEqual(pick["source"], "auto")
        self.assertEqual(pick["triggerOn"], 5.0)
        self.assertEqual(pick["triggerOff"], 1.8)
        self.assertGreaterEqual(pick["candidateRatio"], 5.0)

    def test_detector_selects_first_arrival_before_later_coda(self):
        class Stats:
            sampling_rate = 20.0
            starttime = datetime.now(timezone.utc) - timedelta(seconds=100)
            endtime = starttime + timedelta(seconds=99.95)
            channel = "HHZ"

        class Trace:
            stats = Stats()

        rng = np.random.default_rng(45)
        Trace.data = rng.normal(0, 0.01, 2000)
        for onset, amplitude in ((40.0, 0.8), (80.0, 0.4)):
            index = int(onset * Stats.sampling_rate)
            t = np.arange(int(5 * Stats.sampling_rate)) / Stats.sampling_rate
            Trace.data[index:index + len(t)] += amplitude * np.sin(2 * np.pi * 3 * t) * np.exp(-1.1 * t)
        pick = detect_recent_candidate(Trace(), "P", recent_seconds=95, trigger_on=2.8, trigger_off=1.1)
        self.assertIsNotNone(pick)
        offset = (datetime.fromisoformat(pick["time"].replace("Z", "+00:00")) - Stats.starttime).total_seconds()
        self.assertAlmostEqual(offset, 40.0, delta=2.0)


class RollingWaveformBufferTests(unittest.TestCase):
    def test_overlapping_fdsn_windows_are_merged_instead_of_reset(self):
        start = datetime(2026, 12, 7, tzinfo=timezone.utc)
        first = np.arange(70, dtype=np.float32)
        buffer = merge_waveform_buffer(None, first, start.timestamp(), start, 1.0)
        second_start = start + timedelta(seconds=60)
        second = np.arange(60, 130, dtype=np.float32)
        buffer = merge_waveform_buffer(buffer, second, second_start.timestamp(), second_start, 1.0)
        self.assertEqual(len(buffer["data"]), 130)
        np.testing.assert_array_equal(buffer["data"], np.arange(130, dtype=np.float32))
        self.assertEqual(buffer["start"], start)

    def test_real_gap_resets_sta_lta_history(self):
        start = datetime(2026, 12, 7, tzinfo=timezone.utc)
        buffer = merge_waveform_buffer(None, np.arange(70, dtype=np.float32), start.timestamp(), start, 1.0)
        later = start + timedelta(seconds=80)
        buffer = merge_waveform_buffer(buffer, np.arange(10, dtype=np.float32), later.timestamp(), later, 1.0)
        self.assertEqual(len(buffer["data"]), 10)
        self.assertEqual(buffer["start"], later)


class NetworkCandidateAlertTests(unittest.TestCase):
    def test_two_spatially_compatible_picks_emit_candidate_without_waiting_for_s(self):
        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=64)
        base = "2026-12-07T00:00:00Z"
        associator.add({"network": "CI", "station": "A", "latitude": -33.0, "longitude": -72.0,
                        "phase": "P", "time": base, "candidateRatio": 5.2, "score": 0.8})
        associator.add({"network": "CI", "station": "B", "latitude": -34.0, "longitude": -71.0,
                        "phase": "P", "time": "2026-12-07T00:00:30Z", "candidateRatio": 4.8, "score": 0.7})
        candidates = [row for row in emitted if row.get("type") == "candidate"]
        self.assertTrue(candidates)
        candidate = candidates[-1]["candidate"]
        self.assertEqual(candidate["status"], "network_candidate")
        self.assertEqual(candidate["stationCount"], 2)
        self.assertIsNone(candidate["solution"])
        self.assertEqual(candidate["sCount"], 0)

    def test_two_synthetic_station_traces_produce_a_visible_network_candidate(self):
        """Exercise the real worker path: buffer -> STA/LTA/AIC -> pick -> association -> candidate."""
        from datetime import datetime, timedelta, timezone
        import queue
        from unittest.mock import patch

        class FakeTrace:
            def __init__(self, data, header=None):
                self.data = np.asarray(data, dtype=np.float64)
                header = header or {}
                self.stats = types.SimpleNamespace(**header)
                self.stats.endtime = self.stats.starttime + timedelta(seconds=(len(self.data) - 1) / self.stats.sampling_rate)
            def detrend(self, kind):
                if kind == "demean":
                    self.data = self.data - float(np.mean(self.data))
                elif kind == "linear":
                    x = np.arange(len(self.data), dtype=np.float64)
                    coef = np.polyfit(x, self.data, 1)
                    self.data = self.data - np.polyval(coef, x)
            def filter(self, *args, **kwargs):
                return self

        obspy = types.ModuleType("obspy")
        obspy.Trace = FakeTrace
        out = queue.Queue()
        worker = _AutomaticMonitorWorker(out, min_stations=2, max_stations=64)
        worker.mode = "fdsn_poll"
        worker.station_map = {
            ("CI", "A"): {"latitude": -33.0, "longitude": -72.0, "elevation": 0},
            ("CI", "B"): {"latitude": -34.0, "longitude": -71.0, "elevation": 0},
        }
        now = datetime.now(timezone.utc)
        start = now - timedelta(seconds=100)
        sr = 20.0

        def make_signal(event_offset_seconds):
            rng = np.random.default_rng(23)
            data = rng.normal(0.0, 0.01, int(sr * 100)).astype(np.float64)
            idx = int(event_offset_seconds * sr)
            t = np.arange(int(sr * 5)) / sr
            pulse = 0.65 * np.sin(2 * np.pi * 3.0 * t) * np.exp(-t * 1.1)
            data[idx:idx + len(pulse)] += pulse
            return data

        with patch.dict(sys.modules, {"obspy": obspy}):
            for station, latitude, longitude, offset in (("A", -33.0, -72.0, 80.0), ("B", -34.0, -71.0, 84.0)):
                trace = FakeTrace(make_signal(offset), {
                    "network": "CI", "station": station, "location": "00", "channel": "HHZ",
                    "sampling_rate": sr, "starttime": start,
                })
                worker._process_trace(trace)

        messages = []
        while not out.empty():
            messages.append(out.get_nowait())
        picks = [row for row in messages if row.get("type") == "pick"]
        candidates = [row for row in messages if row.get("type") == "candidate"]
        telemetry = [row for row in messages if row.get("type") == "telemetry"]
        self.assertEqual(len(picks), 2, f"Expected two phase picks, got {[row.get('message') for row in messages if row.get('type') == 'status']}")
        self.assertTrue(telemetry, "The UI must receive acquisition telemetry while the detector is processing traces.")
        self.assertGreaterEqual(telemetry[0]["tracePackets"], 1)
        self.assertTrue(candidates, "Two compatible synthetic station arrivals must create a visible network candidate.")
        candidate = candidates[-1]["candidate"]
        self.assertEqual(candidate["stationCount"], 2)
        self.assertEqual(candidate["status"], "network_candidate")
        self.assertIsNone(candidate["solution"])

    def test_national_network_association_keeps_long_p_moveout(self):
        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=64,
                                             association_window_seconds=600)
        associator.add({"network": "CI", "station": "NORTH", "latitude": -18.0, "longitude": -70.0,
                        "phase": "P", "time": "2026-12-07T00:00:00Z", "candidateRatio": 4.5})
        # A far-southern station may record the same national event several
        # minutes later. This used to fall outside the 180-second association buffer.
        associator.add({"network": "CI", "station": "SOUTH", "latitude": -53.0, "longitude": -72.0,
                        "phase": "P", "time": "2026-12-07T00:05:00Z", "candidateRatio": 4.2})
        candidates = [row for row in emitted if row.get("type") == "candidate"]
        self.assertTrue(candidates)
        self.assertEqual(candidates[-1]["candidate"]["stationCount"], 2)
        self.assertEqual(candidates[-1]["candidate"]["pCount"], 2)

    def test_incompatible_p_arrival_pair_does_not_raise_candidate(self):
        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=64)
        associator.add({"network": "CI", "station": "A", "latitude": -33.0, "longitude": -72.0,
                        "phase": "P", "time": "2026-12-07T00:00:00Z", "candidateRatio": 5.2})
        # Only a few kilometres apart: a 45-second P arrival differential is implausible.
        associator.add({"network": "CI", "station": "B", "latitude": -33.03, "longitude": -72.0,
                        "phase": "P", "time": "2026-12-07T00:00:45Z", "candidateRatio": 5.0})
        self.assertFalse(any(row.get("type") == "candidate" for row in emitted))


class TwoStationMagnitudePipelineTests(unittest.TestCase):
    def test_two_station_solution_attempts_magnitude_even_with_poor_condition_number(self):
        emitted = []
        magnitude_jobs = []
        associator = _AutoNetworkAssociator(
            emitted.append, min_stations=2, max_stations=64,
            magnitude_callback=magnitude_jobs.append, magnitude_switch_threshold=4.7,
        )
        picks = [
            {"network": "CI", "station": "A", "latitude": -33.0, "longitude": -72.0,
             "phase": "P", "time": "2026-12-07T00:00:00Z", "score": 0.8},
            {"network": "CI", "station": "A", "latitude": -33.0, "longitude": -72.0,
             "phase": "S", "time": "2026-12-07T00:00:08Z", "score": 0.8},
            {"network": "CI", "station": "B", "latitude": -34.0, "longitude": -71.0,
             "phase": "P", "time": "2026-12-07T00:00:04Z", "score": 0.8},
            {"network": "CI", "station": "B", "latitude": -34.0, "longitude": -71.0,
             "phase": "S", "time": "2026-12-07T00:00:14Z", "score": 0.8},
        ]
        fake_solution = {
            "latitude": -33.4, "longitude": -71.6, "depthKm": 10.0,
            "depthConstrained": True, "usedStations": 2, "usedPicks": 4,
            "originTime": "2026-12-07T00:00:00Z", "converged": True,
            "conditionNumber": 2.5e9, "rmsSeconds": 3.8,
            "depthAtSearchBoundary": False, "azimuthalGapDeg": 350.0,
        }
        from unittest.mock import patch
        associator._solve_lock.acquire()
        with patch("app.locate_solution", return_value=fake_solution):
            associator._solve_cluster(picks, station_count=2)
        self.assertEqual(len(associator.events), 1)
        self.assertEqual(associator.events[0]["stationCount"], 2)
        self.assertEqual(associator.events[0]["status"], "preliminar_baja_confianza")
        self.assertEqual(len(magnitude_jobs), 1)
        self.assertEqual(magnitude_jobs[0]["magnitudeEligibility"], "preliminary_two_station")
        self.assertEqual(magnitude_jobs[0]["magnitude"]["threshold"], 4.7)


class PredictedSMagnitudeWindowTests(unittest.TestCase):
    def test_missing_observed_s_gets_a_tauP_window_without_creating_an_observed_pick(self):
        class Arrival:
            time = 42.5
        class FakeTauP:
            def get_travel_times(self, source_depth_in_km, distance_in_degree, phase_list):
                self.args = (source_depth_in_km, distance_in_degree, phase_list)
                return [Arrival()]
        geodetics = types.ModuleType("obspy.geodetics")
        geodetics.locations2degrees = lambda *args: 2.0
        obspy = types.ModuleType("obspy")
        obspy.__path__ = []
        model = FakeTauP()
        with patch.dict(sys.modules, {"obspy": obspy, "obspy.geodetics": geodetics}):
            arrival_epoch = _predict_s_arrival_epoch(model, 1000.0, 10.0, -33.0, -72.0, -34.0, -71.0)
        self.assertEqual(arrival_epoch, 1042.5)
        self.assertEqual(model.args[2], ["S", "Sn", "Sg"])

    def test_candidate_remains_visible_when_location_quality_fails(self):
        from unittest.mock import patch

        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=64)
        p1 = {"network": "CI", "station": "A", "latitude": -33.0, "longitude": -72.0,
              "phase": "P", "time": "2026-12-07T00:00:00Z", "candidateRatio": 5.2, "score": 0.8}
        p2 = {"network": "CI", "station": "B", "latitude": -34.0, "longitude": -71.0,
              "phase": "P", "time": "2026-12-07T00:00:30Z", "candidateRatio": 4.8, "score": 0.7}
        s1 = {**p1, "phase": "S", "time": "2026-12-07T00:00:18Z", "candidateRatio": 4.0}
        associator._publish_network_candidate([p1, p2], [p1, p2, s1])
        self.assertEqual(len(associator.events), 1)
        associator._solve_lock.acquire()
        bad_solution = {
            "converged": False, "depthConstrained": True, "usedStations": 2,
            "latitude": -33.5, "longitude": -71.5, "rmsSeconds": 8.0,
            "conditionNumber": None, "depthAtSearchBoundary": False,
            "azimuthalGapDeg": 350, "quality": "Solucion debil",
        }
        with patch("app.locate_solution", return_value=bad_solution):
            associator._solve_cluster([p1, p2, s1], 2)
        self.assertEqual(len(associator.events), 1)
        self.assertEqual(associator.events[0]["status"], "location_failed")
        self.assertIn("locationAttempt", associator.events[0])
        self.assertTrue(associator.events[0]["locationAttempt"]["terminal"])
        self.assertEqual(associator.events[0]["magnitude"]["status"], "not_calculated")

    def test_candidate_remains_visible_when_locator_throws(self):
        from unittest.mock import patch

        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=64)
        p1 = {"network": "CI", "station": "A", "latitude": -33.0, "longitude": -72.0,
              "phase": "P", "time": "2026-12-07T00:00:00Z", "candidateRatio": 5.2}
        p2 = {"network": "CI", "station": "B", "latitude": -34.0, "longitude": -71.0,
              "phase": "P", "time": "2026-12-07T00:00:30Z", "candidateRatio": 4.8}
        s1 = {**p1, "phase": "S", "time": "2026-12-07T00:00:18Z", "candidateRatio": 4.0}
        associator._publish_network_candidate([p1, p2], [p1, p2, s1])
        associator._solve_lock.acquire()
        with patch("app.locate_solution", side_effect=RuntimeError("No se encontraron fases teoricas compatibles")):
            associator._solve_cluster([p1, p2, s1], 2)
        self.assertEqual(len(associator.events), 1)
        self.assertEqual(associator.events[0]["status"], "location_failed")
        self.assertIn("locationAttempt", associator.events[0])
        self.assertTrue(associator.events[0]["locationAttempt"]["terminal"])
        self.assertIn("fases teoricas", associator.events[0]["locationAttempt"]["message"])


class TwoStationAssociationTests(unittest.TestCase):
    def test_two_p_picks_and_one_s_are_associated_without_four_station_barrier(self):
        from datetime import datetime, timezone, timedelta
        from unittest.mock import patch

        emitted = []
        magnitude_jobs = []
        associator = _AutoNetworkAssociator(
            emitted.append, min_stations=2, max_stations=64,
            magnitude_callback=magnitude_jobs.append,
        )
        now = datetime.now(timezone.utc)
        def pick(station, phase, seconds, lat, lon):
            return {
                "network": "CI", "station": station, "latitude": lat, "longitude": lon,
                "elevation": 0, "phase": phase,
                "time": (now + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z"),
                "score": 0.9, "candidateRatio": 5.1, "source": "auto", "confirmed": False,
            }
        picks = [
            pick("A", "P", 0, -33.0, -72.0),
            pick("B", "P", 4, -34.0, -71.0),
            pick("A", "S", 9, -33.0, -72.0),
        ]
        fake_solution = {
            "latitude": -33.5, "longitude": -71.5, "depthKm": 10.0,
            "depthConstrained": True, "usedStations": 2, "usedPicks": 3,
            "originTime": now.isoformat().replace("+00:00", "Z"), "converged": True,
            "conditionNumber": 2.0e9, "rmsSeconds": 3.0,
            "depthAtSearchBoundary": False, "azimuthalGapDeg": 350.0,
        }
        class ImmediateThread:
            def __init__(self, target, args=(), **kwargs):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)
        with patch("app.locate_solution", return_value=fake_solution), \
             patch("app.threading.Thread", ImmediateThread):
            for row in picks:
                associator.add(row)
        self.assertEqual(len(associator.events), 1)
        self.assertEqual(associator.events[0]["stationCount"], 2)
        self.assertEqual(associator.events[0]["pickCount"], 3)
        self.assertEqual(len(magnitude_jobs), 1)


class TwoStationLocatorTests(unittest.TestCase):
    def test_monitor_locate_accepts_two_picks_and_one_s_for_preliminary_solution(self):
        import math
        from datetime import datetime, timezone
        from unittest.mock import patch
        from app import MonitorLocateRequest, monitor_locate

        def distance_degrees(lat1, lon1, lat2, lon2):
            mean_lat = math.radians((lat1 + lat2) / 2.0)
            north = (lat1 - lat2) * 111.195
            east = (lon1 - lon2) * 111.195 * math.cos(mean_lat)
            return math.hypot(north, east) / 111.195

        def gps_distance_azimuth(lat1, lon1, lat2, lon2):
            ddeg = distance_degrees(lat1, lon1, lat2, lon2)
            distance_m = ddeg * 111195.0
            y = math.sin(math.radians(lon2-lon1)) * math.cos(math.radians(lat2))
            x = (math.cos(math.radians(lat1))*math.sin(math.radians(lat2)) -
                 math.sin(math.radians(lat1))*math.cos(math.radians(lat2))*math.cos(math.radians(lon2-lon1)))
            az = (math.degrees(math.atan2(y, x)) + 360) % 360
            return distance_m, az, (az + 180) % 360

        class Arrival:
            def __init__(self, time): self.time = time

        class FakeTauP:
            def __init__(self, model): self.model = model
            def get_travel_times(self, source_depth_in_km, distance_in_degree, phase_list):
                phase = phase_list[0][0]
                if phase == "P":
                    value = 4.0 + distance_in_degree * 17.0 + source_depth_in_km * 0.06
                else:
                    value = 7.0 + distance_in_degree * 29.0 + source_depth_in_km * 0.10
                return [Arrival(value)]

        geo = types.ModuleType("obspy.geodetics")
        geo.locations2degrees = distance_degrees
        geo.gps2dist_azimuth = gps_distance_azimuth
        taup = types.ModuleType("obspy.taup")
        taup.TauPyModel = FakeTauP
        obspy = types.ModuleType("obspy")
        obspy.__path__ = []
        origin = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
        stations = [(-33.0, -72.0, "A"), (-34.1, -70.8, "B")]
        event_lat, event_lon, depth = -33.6, -71.4, 10.0
        picks = []
        for station_index, (slat, slon, station) in enumerate(stations):
            ddeg = distance_degrees(event_lat, event_lon, slat, slon)
            p_time = origin.timestamp() + 4.0 + ddeg * 17.0 + depth * 0.06
            s_time = origin.timestamp() + 7.0 + ddeg * 29.0 + depth * 0.10
            phase_rows = [("P", p_time)]
            # Only one of the two stations needs a picked S: the other station's
            # S window can be predicted from TauP for the magnitude pipeline.
            if station_index == 0:
                phase_rows.append(("S", s_time))
            for phase, timestamp in phase_rows:
                picks.append({
                    "network": "CI", "station": station, "latitude": slat,
                    "longitude": slon, "elevation": 0, "phase": phase,
                    "time": datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z"),
                    "source": "auto", "confirmed": False,
                })
        payload = MonitorLocateRequest(picks=picks, model="iasp91")
        with patch.dict(sys.modules, {
            "obspy": obspy,
            "obspy.geodetics": geo,
            "obspy.taup": taup,
        }):
            result = monitor_locate(payload)
        self.assertEqual(result["usedStations"], 2)
        self.assertEqual(result["usedPicks"], 3)
        self.assertTrue(result["depthConstrained"])
        self.assertEqual(result["depthKm"], 10.0)
        self.assertTrue(result["automatic"])


class FdsnAdaptiveArchiveDelayTests(unittest.TestCase):
    def test_empty_archive_window_increases_lag_gradually(self):
        self.assertEqual(_next_fdsn_adaptive_delay(60, 60, has_data=False), 90)
        self.assertEqual(_next_fdsn_adaptive_delay(90, 60, has_data=False), 120)

    def test_successful_cycles_gradually_return_to_configured_floor(self):
        self.assertEqual(_next_fdsn_adaptive_delay(120, 60, has_data=True, success_streak=4), 120)
        self.assertEqual(_next_fdsn_adaptive_delay(120, 60, has_data=True, success_streak=5), 105)
        self.assertEqual(_next_fdsn_adaptive_delay(75, 60, has_data=True, success_streak=5), 60)

    def test_adaptive_lag_is_capped(self):
        self.assertEqual(_next_fdsn_adaptive_delay(300, 60, has_data=False), 300)

    def test_archive_delay_can_exceed_request_window(self):
        settings = normalize_monitor_settings({"fdsnWindowSeconds": 90, "fdsnDelaySeconds": 180})
        self.assertEqual(settings["fdsnWindowSeconds"], 90)
        self.assertEqual(settings["fdsnDelaySeconds"], 180)

    def test_legacy_short_archive_lag_is_clamped_to_supported_floor(self):
        settings = normalize_monitor_settings({"fdsnDelaySeconds": 18})
        self.assertEqual(settings["fdsnDelaySeconds"], 30)


if __name__ == "__main__":
    unittest.main()
