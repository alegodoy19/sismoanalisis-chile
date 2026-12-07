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
    detect_recent_candidate,
    normalize_monitor_settings,
)


class MonitorConfigurationTests(unittest.TestCase):
    def test_defaults_are_chile_wide_and_magnitude_threshold_is_operational(self):
        cfg = normalize_monitor_settings({})
        self.assertEqual(cfg["region"]["minlatitude"], -57.0)
        self.assertEqual(cfg["magnitudeSwitchThreshold"], 4.5)
        self.assertEqual(cfg["maximumRmsSeconds"], 2.5)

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
        self.assertEqual({c["channel"] for c in channels}, {"HHZ", "HHN"})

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


if __name__ == "__main__":
    unittest.main()
