import queue
import unittest
from unittest.mock import patch

from app import _AutomaticMonitorWorker, _AutoNetworkAssociator, _query_fdsn_availability


class FakeResponse:
    def __init__(self, status_code=200, text="", content=None):
        self.status_code = status_code
        self.text = text
        self.content = (text.encode("utf-8") if content is None and text else (content or b""))


class V13AvailabilityTests(unittest.TestCase):
    def station(self):
        return {
            "network": "CX", "station": "TEST",
            "channels": [
                {"channel": "HHZ", "location": "00"},
                {"channel": "HHN", "location": "00"},
                {"channel": "HHE", "location": "00"},
                {"channel": "BHZ", "location": ""},
            ],
        }

    def test_availability_uses_get_selections_per_station_location_group(self):
        text = (
            "#Network Station Location Channel Quality SampleRate Earliest Latest\n"
            "CX TEST 00 HHZ D 100.0 2026-12-08T05:00:00Z 2026-12-08T05:03:00Z\n"
        )
        with patch("app.requests.get", side_effect=[FakeResponse(200, text), FakeResponse(204)]) as get_mock, \
             patch("app.requests.post") as post_mock:
            result = _query_fdsn_availability(
                [self.station()], "2026-12-08T05:00:00Z", "2026-12-08T05:03:00Z"
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["queriedSelections"], 2)
        self.assertEqual(result["spanCount"], 1)
        self.assertEqual(result["latestEndUTC"], "2026-12-08T05:03:00Z")
        self.assertEqual(get_mock.call_count, 2)
        self.assertFalse(post_mock.called)
        sent = [call.kwargs["params"] for call in get_mock.call_args_list]
        selection_map = {(row["location"], row["channel"]) for row in sent}
        self.assertEqual(selection_map, {("00", "HHE,HHN,HHZ"), ("--", "BHZ")})

    def test_availability_no_data_is_not_reported_as_bad_request(self):
        with patch("app.requests.get", return_value=FakeResponse(204)) as get_mock:
            result = _query_fdsn_availability(
                [self.station()], "2026-12-08T05:00:00Z", "2026-12-08T05:03:00Z"
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["spanCount"], 0)
        self.assertEqual(result["emptySelections"], 2)
        self.assertEqual(get_mock.call_count, 2)
        self.assertIn("0 segmentos", result["message"])

    def test_availability_exposes_real_get_errors_and_selection_id(self):
        with patch("app.requests.get", return_value=FakeResponse(400, "Bad selection", b"Bad selection")):
            result = _query_fdsn_availability(
                [self.station()], "2026-12-08T05:00:00Z", "2026-12-08T05:03:00Z", max_requests=1
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["queriedSelections"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("CX.TEST", result["errors"][0]["selection"])
        self.assertIn("HTTP 400", result["errors"][0]["message"])


class V13PendingSPhaseTests(unittest.TestCase):
    def pick(self, phase, time):
        return {
            "network": "CX", "station": "STA1",
            "latitude": -33.0, "longitude": -72.0, "elevation": 0,
            "phase": phase, "time": time, "candidateRatio": 4.0,
            "source": "auto", "confirmed": False,
            "channel": "HHN" if phase == "S" else "HHZ",
        }

    def test_pending_s_is_released_only_when_it_follows_the_p_arrival(self):
        from app import parse_utc
        worker = _AutomaticMonitorWorker(queue.Queue())
        p_pick = self.pick("P", "2026-12-08T05:00:00Z")
        s_pick = self.pick("S", "2026-12-08T05:00:08Z")
        self.assertFalse(worker._handle_s_phase_candidate(s_pick))
        self.assertTrue(worker._publish_detected_pick(p_pick))
        p_epoch = parse_utc(p_pick["time"]).timestamp()
        released = worker._flush_pending_s_candidates("CX", "STA1", p_epoch)
        self.assertEqual(released, 1)
        phases = [row["phase"] for row in worker.associator.picks]
        self.assertIn("P", phases)
        self.assertIn("S", phases)
        self.assertEqual(worker.detected_pick_count, 2)

    def test_invalid_horizontal_candidate_is_not_queued_when_p_is_already_known(self):
        worker = _AutomaticMonitorWorker(queue.Queue())
        p_pick = self.pick("P", "2026-12-08T05:00:00Z")
        early_s = self.pick("S", "2026-12-08T05:00:00.5Z")
        worker._publish_detected_pick(p_pick)
        self.assertFalse(worker._handle_s_phase_candidate(early_s))
        self.assertNotIn(("CX", "STA1"), worker.pending_s_candidates)
        self.assertEqual([row["phase"] for row in worker.associator.picks], ["P"])

    def test_pending_horizontal_onset_before_p_is_discarded(self):
        from app import parse_utc
        worker = _AutomaticMonitorWorker(queue.Queue())
        early_horizontal = self.pick("S", "2026-12-08T05:00:00Z")
        p_pick = self.pick("P", "2026-12-08T05:00:03Z")
        worker._handle_s_phase_candidate(early_horizontal)
        worker._publish_detected_pick(p_pick)
        p_epoch = parse_utc(p_pick["time"]).timestamp()
        released = worker._flush_pending_s_candidates("CX", "STA1", p_epoch)
        self.assertEqual(released, 0)
        self.assertEqual([row["phase"] for row in worker.associator.picks], ["P"])
        self.assertNotIn(("CX", "STA1"), worker.pending_s_candidates)


class V13POnlyLocationAttemptTests(unittest.TestCase):
    def test_three_p_stations_attempt_fixed_depth_location_and_expose_status(self):
        from datetime import datetime, timedelta, timezone

        emitted = []
        associator = _AutoNetworkAssociator(emitted.append, min_stations=2, max_stations=8)
        origin = datetime(2026, 12, 8, 5, 0, 0, tzinfo=timezone.utc)
        stations = [
            ("CX", "A", -33.0, -71.0, 25.0),
            ("CX", "B", -34.0, -72.0, 31.0),
            ("CX", "C", -32.0, -72.5, 35.0),
        ]
        def fake_location(picks, model):
            return {
                "converged": True, "latitude": -33.5, "longitude": -73.0,
                "depthKm": 10.0, "depthConstrained": True,
                "usedStations": 3, "usedPicks": 3,
                "originTime": origin.isoformat().replace("+00:00", "Z"),
                "rmsSeconds": 0.5, "conditionNumber": None,
                "depthAtSearchBoundary": False, "azimuthalGapDeg": 140.0,
                "quality": "preliminar",
                "depthConstraintReason": "Profundidad fijada a 10 km: no se dispone de fase S observada.",
            }
        class ImmediateThread:
            def __init__(self, target, args=(), **kwargs):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)

        with patch("app.locate_solution", side_effect=fake_location), \
             patch("app.threading.Thread", ImmediateThread):
            for i, (net, sta, lat, lon, seconds) in enumerate(stations):
                associator.add({
                    "network": net, "station": sta, "latitude": lat, "longitude": lon,
                    "phase": "P", "time": (origin + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z"),
                    "candidateRatio": 4.5, "score": 0.8, "confirmed": False,
                })

        self.assertTrue(any(row.get("type") == "association" and row.get("status") == "localizando" for row in emitted))
        self.assertTrue(any(row.get("type") == "event" for row in emitted))
        event = next(row["event"] for row in emitted if row.get("type") == "event")
        self.assertTrue(event["solution"]["depthConstrained"])
        self.assertEqual(event["solution"]["depthKm"], 10.0)


if __name__ == "__main__":
    unittest.main()
