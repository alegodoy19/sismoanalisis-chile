"""Adapter tests for PyOcto's documented pandas interface.

The CI container used to assemble this ZIP does not have the compiled PyOcto
wheel, so these tests inject a small API-compatible test double. They validate
our conversion, regional partitioning and result gates; they are not a real
PyOcto scientific integration test.
"""
from __future__ import annotations

import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd

from pyocto_engine import associate_with_pyocto, _build_regional_groups, PyOctoUnavailable


class FakeAssociator:
    last = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.station_frame = None
        self.pick_frame = None
        FakeAssociator.last = self

    @classmethod
    def from_area(cls, **kwargs):
        return cls(**kwargs)

    def transform_stations(self, stations):
        self.station_frame = stations.copy()
        self.station_frame["x"] = 0.0
        self.station_frame["y"] = 0.0
        self.station_frame["z"] = -self.station_frame["elevation"] / 1000.0
        return self.station_frame

    def associate(self, picks, stations):
        self.pick_frame = picks.copy()
        assignments = picks.copy()
        assignments["event_idx"] = 1
        assignments["pick_idx"] = range(len(assignments))
        assignments["residual"] = 0.35
        events = pd.DataFrame([{
            "idx": 1,
            "time": float(picks["time"].min()) - 8.0,
            "x": -7300.0,
            "y": -3800.0,
            "z": 20.0,
            "picks": len(picks),
        }])
        return events, assignments

    def transform_events(self, events):
        events = events.copy()
        events["latitude"] = -34.0
        events["longitude"] = -73.0
        events["depth"] = 20.0
        return events


class FakeVelocityModel0D:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def make_fake_pyocto():
    root = types.ModuleType("pyocto")
    associator = types.ModuleType("pyocto.associator")
    associator.OctoAssociator = FakeAssociator
    associator.VelocityModel0D = FakeVelocityModel0D
    root.associator = associator
    return {"pyocto": root, "pyocto.associator": associator}


class PyOctoAdapterTests(unittest.TestCase):
    def setUp(self):
        self.origin = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
        self.rows = []
        for i in range(9):
            lat = -34.0 + (i % 3) * 0.6
            lon = -73.5 + (i // 3) * 0.5
            p_epoch = self.origin.timestamp() + 8 + i * 0.15
            self.rows.append({
                "network": "C1", "station": f"ST{i:02d}",
                "latitude": lat, "longitude": lon, "elevation": 25.0,
                "phase": "P", "time": datetime.fromtimestamp(p_epoch, timezone.utc).isoformat().replace("+00:00", "Z"),
                "candidateRatio": 4.0 + i * 0.1, "source": "STA/LTA",
            })
            if i < 4:
                s_epoch = p_epoch + 15.0
                self.rows.append({
                    "network": "C1", "station": f"ST{i:02d}",
                    "latitude": lat, "longitude": lon, "elevation": 25.0,
                    "phase": "S", "time": datetime.fromtimestamp(s_epoch, timezone.utc).isoformat().replace("+00:00", "Z"),
                    "candidateRatio": 3.5, "source": "STA/LTA",
                })

    def test_adapter_uses_pyocto_and_returns_validated_event(self):
        with patch.dict(sys.modules, make_fake_pyocto()):
            association, diagnostic = associate_with_pyocto(self.rows, min_stations=6)
        self.assertIsNotNone(association)
        self.assertEqual(diagnostic["status"], "associated")
        self.assertEqual(association["engine"], "pyocto")
        self.assertEqual(association["stations"], 9)
        self.assertGreaterEqual(association["supportRatio"], 0.30)
        self.assertTrue(association["method"].startswith("PyOcto"))
        self.assertTrue(all(row["time"].endswith("Z") for row in association["picks"]))
        self.assertEqual(FakeAssociator.last.kwargs["n_threads"], 1)
        self.assertEqual(FakeAssociator.last.kwargs["zlim"], (0.0, 700.0))
        self.assertEqual(FakeAssociator.last.kwargs["time_before"], 300.0)
        self.assertEqual(FakeAssociator.last.kwargs["n_p_picks"], 6)
        self.assertTrue({"station", "phase", "time"}.issubset(FakeAssociator.last.pick_frame.columns))
        self.assertTrue({"id", "x", "y", "z"}.issubset(FakeAssociator.last.station_frame.columns))
        self.assertTrue(set(FakeAssociator.last.pick_frame["station"]).issubset(
            set(FakeAssociator.last.station_frame["id"])
        ))

    def test_duplicate_sta_lta_retriggers_do_not_inflate_station_count(self):
        # A near-identical retrigger is collapsed, but a later arrival remains
        # available so PyOcto can associate a second event in the same window.
        near_duplicate = dict(
            self.rows[0],
            time=(self.origin + timedelta(seconds=9)).isoformat().replace("+00:00", "Z"),
            candidateRatio=9.0,
        )
        second_event_pick = dict(
            self.rows[0],
            time=(self.origin + timedelta(seconds=50)).isoformat().replace("+00:00", "Z"),
            candidateRatio=5.0,
        )
        rows = self.rows + [near_duplicate, second_event_pick]
        with patch.dict(sys.modules, make_fake_pyocto()):
            association, diagnostic = associate_with_pyocto(rows, min_stations=6)
        self.assertIsNotNone(association)
        self.assertEqual(association["stations"], 9)
        first_station_picks = FakeAssociator.last.pick_frame[
            (FakeAssociator.last.pick_frame["station"] == "C1.ST00")
            & (FakeAssociator.last.pick_frame["phase"] == "P")
        ]
        self.assertEqual(len(first_station_picks), 2)

    def test_old_station_triggers_do_not_inflate_current_regional_denominator(self):
        old_rows = []
        for index in range(5):
            old_epoch = self.origin.timestamp() - 1800 - index
            old_rows.append({
                "network": "C1", "station": f"OLD{index:02d}",
                "latitude": -34.0, "longitude": -73.0, "elevation": 0,
                "phase": "P", "time": datetime.fromtimestamp(old_epoch, timezone.utc).isoformat(),
                "candidateRatio": 5.0,
            })
        with patch.dict(sys.modules, make_fake_pyocto()):
            association, diagnostic = associate_with_pyocto(self.rows + old_rows, min_stations=6)
        self.assertIsNotNone(association)
        self.assertEqual(diagnostic["candidateStations"], 9)
        self.assertEqual(association["eligibleStations"], 9)

    def test_association_is_scoped_to_regional_station_neighbourhoods(self):
        stations = {
            f"C1.S{i}": {"latitude": -18.0 - i * 1.3, "longitude": -70.0, "epoch": 1}
            for i in range(12)
        }
        groups = _build_regional_groups(stations, radius_km=600, max_regions=5, min_stations=5)
        self.assertTrue(groups)
        self.assertLess(max(len(group) for group in groups), len(stations))
        self.assertLessEqual(len(groups), 5)

    def test_no_association_if_pyocto_assigns_too_few_stations(self):
        class SparseAssociator(FakeAssociator):
            def associate(self, picks, stations):
                selected = picks.iloc[:4].copy()
                selected["event_idx"] = 1
                selected["pick_idx"] = range(len(selected))
                selected["residual"] = 0.1
                return pd.DataFrame([{"idx": 1, "time": float(picks["time"].min()) - 8,
                                      "x": 0.0, "y": 0.0, "z": 10.0, "picks": 4}]), selected
        modules = make_fake_pyocto()
        modules["pyocto.associator"].OctoAssociator = SparseAssociator
        with patch.dict(sys.modules, modules):
            association, diagnostic = associate_with_pyocto(self.rows, min_stations=6)
        self.assertIsNone(association)
        self.assertEqual(diagnostic["status"], "no_association")

    def test_missing_compiled_dependency_is_explicit(self):
        with patch.dict(sys.modules, {"pyocto": None, "pyocto.associator": None}):
            with self.assertRaises(PyOctoUnavailable):
                associate_with_pyocto(self.rows, min_stations=6)

    def test_engine_diagnostics_do_not_mark_incomplete_pipeline_ready(self):
        from pyocto_engine import engine_status
        # The local test runner has no ObsPy or PyOcto, so it must be reported
        # as degraded rather than green just because the web server itself runs.
        status = engine_status()
        self.assertFalse(status["pipelineReady"])
        self.assertIn("incompleto", status["automaticPipeline"])


    def test_automatic_monitor_fails_closed_when_pyocto_is_missing(self):
        from app import _AutoNetworkAssociator, _associate_p_arrivals_grid
        with patch("app.associate_with_pyocto", side_effect=PyOctoUnavailable("missing")), \
             patch("app._associate_p_arrivals_grid", side_effect=AssertionError("legacy grid must not run")):
            emitted = []
            associator = _AutoNetworkAssociator(emitted.append, min_stations=6, max_stations=16)
            for row in self.rows:
                associator.add(row)
            with associator._solve_timer_lock:
                if associator._solve_timer:
                    associator._solve_timer.cancel()
                    associator._solve_timer = None
            associator._try_solve(force=True)
        self.assertFalse(associator.events)
        statuses = [item.get("status") for item in emitted if item.get("type") == "association"]
        self.assertIn("engine_unavailable", statuses)

    def test_automatic_monitor_uses_pyocto_before_legacy_grid(self):
        from app import _AutoNetworkAssociator, _associate_p_arrivals_grid
        # Build a coherent synthetic P cluster using the legacy test fixture,
        # then return it through the PyOcto adapter boundary. The test verifies
        # routing, not PyOcto's compiled scientific calculation.
        source = (-34.2, -74.3)
        vp = 6.4
        p_rows = []
        s_rows = []
        for i in range(9):
            lat = -32.0 - (i % 3) * 1.1
            lon = -71.0 - (i // 3) * 0.8
            distance = _haversine(lat, lon, source[0], source[1])
            arrival = self.origin + timedelta(seconds=(distance * distance + 100.0) ** 0.5 / vp)
            row = {
                "network": "C1", "station": f"AUTO{i}", "latitude": lat, "longitude": lon,
                "elevation": 0.0, "phase": "P", "time": arrival.isoformat().replace("+00:00", "Z"),
                "candidateRatio": 5.0, "source": "STA/LTA",
            }
            p_rows.append(row)
            if i < 3:
                s_rows.append({**row, "phase": "S", "time": (arrival + timedelta(seconds=15)).isoformat().replace("+00:00", "Z")})
        with patch("app.associate_with_pyocto", return_value=({
            "picks": p_rows + s_rows, "latitudeSeed": source[0], "longitudeSeed": source[1],
            "originTimeSeed": self.origin.isoformat().replace("+00:00", "Z"),
            "originSpreadRmsSeconds": 0.4, "stations": 9, "eligibleStations": 9,
            "requiredStations": 6, "supportRatio": 1.0, "velocityKmS": 6.2,
            "method": "PyOcto 0.2.2 test adapter", "engine": "pyocto",
        }, {"status": "associated"})), patch("app._associate_p_arrivals_grid", side_effect=AssertionError("legacy grid must not run")):
            emitted = []
            associator = _AutoNetworkAssociator(emitted.append, min_stations=6, max_stations=16)
            for row in p_rows + s_rows:
                associator.add(row)
            with associator._solve_timer_lock:
                if associator._solve_timer:
                    associator._solve_timer.cancel()
                    associator._solve_timer = None
            with patch("app.threading.Thread", _NoStartThread):
                associator._try_solve(force=True)
        self.assertEqual(len(associator.events), 1)
        event = associator.events[0]
        self.assertEqual(event["associationMethod"], "PyOcto 0.2.2 test adapter")
        self.assertEqual(event["pCount"], 9)
        self.assertEqual(event["sCount"], 3)
        self.assertEqual(event["solution"]["model"], "PyOcto regional 0D (semilla)")

    def test_localizer_uses_only_s_picks_assigned_by_pyocto(self):
        from app import _AutoNetworkAssociator
        source = (-34.2, -74.3)
        p_rows = []
        assigned_s = []
        for i in range(9):
            row = {
                "network": "C1", "station": f"SAFE{i}",
                "latitude": -33.0 - (i % 3) * 0.4,
                "longitude": -72.0 - (i // 3) * 0.4,
                "elevation": 0.0, "phase": "P",
                "time": (self.origin + timedelta(seconds=8 + i * 0.1)).isoformat().replace("+00:00", "Z"),
                "candidateRatio": 5.0, "source": "STA/LTA",
            }
            p_rows.append(row)
            if i < 3:
                assigned_s.append({
                    **row, "phase": "S",
                    "time": (parse_test_utc(row["time"]) + timedelta(seconds=15)).isoformat().replace("+00:00", "Z"),
                    "candidateRatio": 4.0,
                })
        associated = {
            "picks": p_rows + assigned_s,
            "latitudeSeed": source[0], "longitudeSeed": source[1],
            "originTimeSeed": self.origin.isoformat().replace("+00:00", "Z"),
            "originSpreadRmsSeconds": 0.5, "stations": 9, "eligibleStations": 9,
            "requiredStations": 6, "supportRatio": 1.0, "velocityKmS": 6.2,
            "method": "PyOcto test", "engine": "pyocto",
        }
        # This very strong but unassigned S trigger is noise / possibly another
        # event. The locator must not borrow it from the raw live window.
        unassigned_noise_s = {
            **p_rows[0], "phase": "S",
            "time": (parse_test_utc(p_rows[0]["time"]) + timedelta(seconds=75)).isoformat().replace("+00:00", "Z"),
            "candidateRatio": 99.0,
        }
        captured = {}
        class CaptureThread:
            def __init__(self, target, args=(), **kwargs):
                captured["args"] = args
            def start(self):
                return None
        with patch("app.associate_with_pyocto", return_value=(associated, {"status": "associated"})), \
             patch("app.threading.Thread", CaptureThread):
            emitted = []
            associator = _AutoNetworkAssociator(emitted.append, min_stations=6, max_stations=16)
            associator.picks.extend(p_rows + assigned_s + [unassigned_noise_s])
            associator._try_solve(force=True)
        selected = captured["args"][0]
        selected_s_times = {row["time"] for row in selected if row["phase"] == "S"}
        self.assertEqual(selected_s_times, {row["time"] for row in assigned_s})
        self.assertNotIn(unassigned_noise_s["time"], selected_s_times)



def parse_test_utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

def _haversine(lat1, lon1, lat2, lon2):
    r = 6371.0088
    import math
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1, math.sqrt(h)))


class _NoStartThread:
    def __init__(self, target, args=(), **kwargs):
        self.target, self.args = target, args

    def start(self):
        pass


if __name__ == "__main__":
    unittest.main()
