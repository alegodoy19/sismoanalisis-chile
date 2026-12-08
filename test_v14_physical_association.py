import random
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app import (
    _associate_p_arrivals_grid,
    _haversine_km,
    _solution_from_p_grid_association,
    _AutoNetworkAssociator,
)


class PhysicalPAssociationTests(unittest.TestCase):
    def setUp(self):
        self.origin = datetime(2026, 12, 8, 5, 0, 0, tzinfo=timezone.utc)
        self.source = (-34.2, -74.3)
        self.vp = 6.4
        self.stations = [
            ("C1", "A", -32.0, -71.0), ("C1", "B", -33.0, -72.0),
            ("C1", "C", -35.0, -72.2), ("C1", "D", -36.0, -71.0),
            ("C1", "E", -31.0, -73.0), ("C1", "F", -34.5, -70.5),
            ("C1", "G", -37.0, -73.0), ("C1", "H", -30.0, -71.5),
            ("C1", "I", -33.5, -75.0), ("C1", "J", -38.0, -72.0),
        ]

    def real_event_picks(self):
        picks = []
        for i, (network, station, lat, lon) in enumerate(self.stations):
            distance = _haversine_km(self.source[0], self.source[1], lat, lon)
            travel = (distance * distance + 100.0) ** 0.5 / self.vp
            jitter = ((i % 3) - 1) * 0.25
            arrival = self.origin + timedelta(seconds=travel + jitter)
            picks.append({
                "network": network, "station": station,
                "latitude": lat, "longitude": lon, "elevation": 0,
                "phase": "P", "time": arrival.isoformat().replace("+00:00", "Z"),
                "candidateRatio": 4.5 + i * 0.02, "source": "auto",
            })
        return picks

    def test_grid_association_finds_known_origin_and_rejects_unrelated_extra_stations(self):
        picks = self.real_event_picks()
        # Add five unrelated detections. They must not move the source solution.
        for i in range(5):
            arrival = self.origin + timedelta(seconds=30 + i * 83)
            picks.append({
                "network": "C1", "station": f"NOISE{i}",
                "latitude": -18.0 - i, "longitude": -70.0,
                "phase": "P", "time": arrival.isoformat().replace("+00:00", "Z"),
                "candidateRatio": 5.0,
            })
        association = _associate_p_arrivals_grid(picks, min_stations=6)
        self.assertIsNotNone(association)
        self.assertGreaterEqual(association["stations"], 6)
        self.assertAlmostEqual(association["latitudeSeed"], self.source[0], delta=0.5)
        self.assertAlmostEqual(association["longitudeSeed"], self.source[1], delta=0.5)
        self.assertLessEqual(association["originSpreadRmsSeconds"], 3.5)
        self.assertGreaterEqual(association["supportRatio"], 0.30)
        self.assertGreaterEqual(association["stations"], association["requiredStations"])

    def test_31_station_chile_network_converges_on_one_synthetic_origin(self):
        import math
        picks = []
        for i in range(31):
            lat = -18.0 - i * 1.15
            lon = -70.5 + 1.2 * math.sin(i * 0.7)
            distance = _haversine_km(self.source[0], self.source[1], lat, lon)
            travel = math.sqrt(distance * distance + 100.0) / self.vp
            jitter = ((i % 5) - 2) * 0.18
            picks.append({
                "network": "C1", "station": f"S{i:02d}",
                "latitude": lat, "longitude": lon, "phase": "P",
                "time": (self.origin + timedelta(seconds=travel + jitter)).isoformat().replace("+00:00", "Z"),
                "candidateRatio": 3.0 + (i % 4) * 0.3,
            })
        association = _associate_p_arrivals_grid(picks, min_stations=6, origin_window_seconds=12.0)
        self.assertIsNotNone(association)
        self.assertEqual(association["stations"], 31)
        self.assertEqual(association["eligibleStations"], 31)
        self.assertEqual(association["requiredStations"], 10)
        self.assertGreaterEqual(association["supportRatio"], 0.30)
        self.assertAlmostEqual(association["latitudeSeed"], self.source[0], delta=0.5)
        self.assertAlmostEqual(association["longitudeSeed"], self.source[1], delta=0.5)

    def test_candidate_support_must_scale_with_number_of_triggered_stations(self):
        # Six genuine arrivals are not enough to label an event if 25 additional
        # stations also produce unrelated P triggers in the same monitoring window.
        real = self.real_event_picks()[:6]
        random.seed(19)
        noise = []
        for i in range(25):
            arrival = self.origin + timedelta(seconds=random.uniform(0.0, 900.0))
            noise.append({
                "network": "C1", "station": f"NOISE{i}",
                "latitude": -18.0 - i * 1.1,
                "longitude": -70.0 + random.uniform(-2.0, 2.0),
                "phase": "P", "time": arrival.isoformat().replace("+00:00", "Z"),
                "candidateRatio": random.uniform(2.2, 7.0),
            })
        self.assertIsNone(_associate_p_arrivals_grid(real + noise, min_stations=6, origin_window_seconds=12.0))

    def test_random_national_triggers_do_not_become_a_single_event(self):
        random.seed(2)
        picks = []
        for i in range(31):
            lat = -18.0 - i * 1.1
            lon = -70.0 + random.uniform(-2.0, 2.0)
            arrival = self.origin + timedelta(seconds=random.uniform(0.0, 900.0))
            picks.append({
                "network": "C1", "station": f"R{i}",
                "latitude": lat, "longitude": lon,
                "phase": "P", "time": arrival.isoformat().replace("+00:00", "Z"),
                "candidateRatio": random.uniform(2.2, 7.0),
            })
        self.assertIsNone(_associate_p_arrivals_grid(picks, min_stations=6))

    def test_duplicate_station_triggers_cannot_inflate_station_count(self):
        pick = {
            "network": "C1", "station": "ONLY", "latitude": -33.0, "longitude": -71.0,
            "phase": "P", "time": self.origin.isoformat().replace("+00:00", "Z"),
            "candidateRatio": 8.0,
        }
        picks = [dict(pick, time=(self.origin + timedelta(seconds=i)).isoformat().replace("+00:00", "Z")) for i in range(12)]
        self.assertIsNone(_associate_p_arrivals_grid(picks, min_stations=6))

    def test_grid_only_fallback_is_explicitly_p_only_and_fixed_depth(self):
        association = _associate_p_arrivals_grid(self.real_event_picks(), min_stations=6)
        self.assertIsNotNone(association)
        solution = _solution_from_p_grid_association(association)
        self.assertIsNotNone(solution)
        self.assertTrue(solution["depthConstrained"])
        self.assertEqual(solution["depthKm"], 10.0)
        self.assertEqual(solution["picksS"], 0)
        self.assertIn("baja confianza", solution["quality"])
        self.assertIsNone(solution["uncertainty"]["horizontalKm"])


    def test_strict_monitor_publishes_a_candidate_and_location_only_after_grid_coherence(self):
        association = _associate_p_arrivals_grid(self.real_event_picks(), min_stations=6)
        self.assertIsNotNone(association)
        emitted = []
        started_magnitude = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=6, max_stations=16,
                                             magnitude_callback=lambda event: started_magnitude.append(event))
        for row in self.real_event_picks():
            associator.add(row)
        with associator._solve_timer_lock:
            if associator._solve_timer is not None:
                associator._solve_timer.cancel()
                associator._solve_timer = None
        class ImmediateThread:
            def __init__(self, target, args=(), **kwargs):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)
        received_seed = {}
        def fail_taup(picks, model_name, initial_guess=None):
            received_seed["value"] = initial_guess
            # The preliminary epicentre must already be visible before TauP starts.
            received_seed["event_visible_before_refinement"] = any(item.get("type") == "event" for item in emitted)
            received_seed["magnitude_started_before_refinement"] = bool(started_magnitude)
            raise RuntimeError("sin refinamiento TauP")
        # The legacy grid is used here only to synthesize a deterministic
        # association fixture. The monitor receives it through the PyOcto
        # adapter boundary, matching the v1.6 production architecture.
        association["engine"] = "pyocto"
        association["method"] = "PyOcto 0.2.2 test fixture"
        with patch("app.associate_with_pyocto", return_value=(association, {"status": "associated"})), \
             patch("app.locate_solution", side_effect=fail_taup), \
             patch("app.threading.Thread", ImmediateThread):
            associator._try_solve(force=True)
        self.assertIsNotNone(received_seed.get("value"))
        self.assertAlmostEqual(received_seed["value"]["latitudeSeed"], self.source[0], delta=0.5)
        self.assertTrue(received_seed.get("event_visible_before_refinement"))
        self.assertTrue(received_seed.get("magnitude_started_before_refinement"))
        self.assertFalse(any(item.get("type") == "candidate" for item in emitted))
        self.assertTrue(any(item.get("type") == "event" for item in emitted))
        self.assertEqual(associator.events[0]["status"], "preliminar_baja_confianza")
        self.assertEqual(associator.events[0]["locationRefinement"]["status"], "fixed_depth")
        self.assertAlmostEqual(associator.events[0]["solution"]["latitude"], self.source[0], delta=0.5)

    def test_strict_monitor_does_not_promote_random_station_triggers(self):
        random.seed(2)
        picks = []
        for i in range(31):
            lat = -18.0 - i * 1.1
            lon = -70.0 + random.uniform(-2.0, 2.0)
            arrival = self.origin + timedelta(seconds=random.uniform(0.0, 900.0))
            picks.append({
                "network": "C1", "station": f"R{i}", "latitude": lat, "longitude": lon,
                "phase": "P", "time": arrival.isoformat().replace("+00:00", "Z"),
                "candidateRatio": random.uniform(2.2, 7.0),
            })
        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=6, max_stations=64)
        for row in picks:
            associator.add(row)
        with associator._solve_timer_lock:
            if associator._solve_timer is not None:
                associator._solve_timer.cancel()
                associator._solve_timer = None
        with patch("app.associate_with_pyocto", return_value=(None, {
            "status": "no_association", "candidateStations": 31,
            "requiredStations": 9,
            "message": "PyOcto no encontró asociación: se necesitan 9 estaciones coherentes.",
        })):
            associator._try_solve(force=True)
        self.assertFalse(any(item.get("type") == "candidate" for item in emitted))
        self.assertFalse(any(item.get("type") == "event" for item in emitted))
        progress = [item for item in emitted if item.get("type") == "association"][-1]
        self.assertEqual(progress["candidateStations"], 28)
        self.assertEqual(progress["rawStations"], 28)
        self.assertEqual(progress["minimum"], 9)
        self.assertIn("9 estaciones coherentes", progress["message"])

    def test_failed_taup_refinement_can_use_only_a_tight_grid_candidate(self):
        association = _associate_p_arrivals_grid(self.real_event_picks(), min_stations=6)
        self.assertIsNotNone(association)
        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=6, max_stations=16)
        associator._solve_lock.acquire()
        with patch("app.locate_solution", side_effect=RuntimeError("TauP no pudo converger")):
            associator._solve_cluster(association["picks"], association["stations"], association)
        self.assertEqual(len(associator.events), 1)
        event = associator.events[0]
        self.assertEqual(event["status"], "preliminar_baja_confianza")
        self.assertTrue(event["solution"]["depthConstrained"])
        self.assertAlmostEqual(event["solution"]["latitude"], self.source[0], delta=0.5)
        self.assertAlmostEqual(event["solution"]["longitude"], self.source[1], delta=0.5)


if __name__ == "__main__":
    unittest.main()
