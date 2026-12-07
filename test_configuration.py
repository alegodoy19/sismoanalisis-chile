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
    _predict_s_arrival_epoch,
    detect_recent_candidate,
    normalize_monitor_settings,
)


class MonitorConfigurationTests(unittest.TestCase):
    def test_defaults_are_chile_wide_and_magnitude_threshold_is_operational(self):
        cfg = normalize_monitor_settings({})
        self.assertEqual(cfg["region"]["minlatitude"], -60.0)
        self.assertEqual(cfg["magnitudeSwitchThreshold"], 4.5)
        self.assertEqual(cfg["maximumRmsSeconds"], 2.5)
        self.assertEqual(DEFAULT_MONITOR_SETTINGS["maxFdsnStations"], 48)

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
        with self.assertRaises(ValueError):
            normalize_monitor_settings({"fdsnWindowSeconds": 30, "fdsnDelaySeconds": 35})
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


class LiveDetectorWiringTests(unittest.TestCase):
    def test_configurable_sta_lta_arguments_reach_obspy_trigger(self):
        # Stub only the ObsPy trigger import: this checks that live-session
        # preferences are wired into the detector, without claiming a waveform
        # processing integration test when ObsPy is not installed here.
        calls = {}
        trigger_module = types.ModuleType("obspy.signal.trigger")

        def classic_sta_lta(data, nsta, nlta):
            calls["windows"] = (nsta, nlta)
            curve = np.zeros(len(data), dtype=float)
            curve[800:830] = 6.2
            return curve

        def trigger_onset(curve, on, off):
            calls["thresholds"] = (on, off)
            return [(800, 829)]

        trigger_module.classic_sta_lta = classic_sta_lta
        trigger_module.trigger_onset = trigger_onset
        obspy_module = types.ModuleType("obspy")
        obspy_module.__path__ = []
        signal_module = types.ModuleType("obspy.signal")
        signal_module.__path__ = []
        with patch.dict(sys.modules, {
            "obspy": obspy_module,
            "obspy.signal": signal_module,
            "obspy.signal.trigger": trigger_module,
        }):
            class Stats:
                sampling_rate = 10.0
                starttime = datetime.now(timezone.utc) - timedelta(seconds=100)
                endtime = starttime + timedelta(seconds=100)
                channel = "HHZ"

            class Trace:
                stats = Stats()
                data = np.random.default_rng(2).normal(0, 0.02, 1000)

            pick = detect_recent_candidate(
                Trace(), "P", recent_seconds=60, sta_seconds=0.4, lta_seconds=6.0,
                trigger_on=5.0, trigger_off=1.8,
            )
        self.assertIsNotNone(pick)
        self.assertEqual(calls["windows"], (4, 60))
        self.assertEqual(calls["thresholds"], (5.0, 1.8))
        self.assertEqual(pick["phase"], "P")
        self.assertEqual(pick["source"], "auto")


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
                "score": 0.9, "source": "auto", "confirmed": False,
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


if __name__ == "__main__":
    unittest.main()
