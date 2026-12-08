import queue
import unittest
import types
from pathlib import Path
from unittest.mock import patch

from app import _AutomaticMonitorWorker


class MonitorObservabilityTests(unittest.TestCase):
    def _station(self, code):
        return {
            "network": "CX", "station": code,
            "latitude": -33.0, "longitude": -72.0, "elevation": 0.0,
            "channels": [
                {"channel": "HHZ", "location": "", "sampleRate": 100.0},
                {"channel": "HHN", "location": "", "sampleRate": 100.0},
                {"channel": "HHE", "location": "", "sampleRate": 100.0},
            ],
            "selector": "HH?", "status": "activo", "latencySeconds": 1.0,
        }

    def test_fdsn_worker_start_failure_is_emitted_to_websocket_queue(self):
        output = queue.Queue()
        worker = _AutomaticMonitorWorker(output, settings={"seedlinkEnabled": False})
        stations = [self._station("AAA"), self._station("BBB")]
        with patch("app.discover_live_stations", return_value=(stations, {"inventoryStations": 2})):
            with patch.object(worker, "_run_fdsn_fallback", side_effect=RuntimeError("fallo sintético de ObsPy")):
                worker.run()
        messages = []
        while not output.empty():
            messages.append(output.get_nowait())
        errors = [row for row in messages if row.get("type") == "error"]
        self.assertTrue(errors)
        self.assertIn("fallo sintético de ObsPy", errors[-1]["message"])

    def test_telemetry_distinguishes_unmapped_traces_and_detector_errors(self):
        output = queue.Queue()
        worker = _AutomaticMonitorWorker(output)
        worker.mode = "fdsn_poll"
        worker.trace_packets_received = 17
        worker.unmapped_trace_packets = 3
        worker.detector_evaluations = 12
        worker.detector_candidates = 4
        worker.processing_errors = 2
        worker.detected_pick_count = 3
        worker.last_processing_error = "filtro sintético falló"
        worker.last_unmapped_trace = "XX.UNKNOWN.HHZ no existe en inventario"
        worker._emit_telemetry_if_due("2026-12-07T23:00:00Z")
        message = output.get_nowait()
        self.assertEqual(message["type"], "telemetry")
        self.assertEqual(message["tracePackets"], 17)
        self.assertEqual(message["unmappedTracePackets"], 3)
        self.assertEqual(message["detectorEvaluations"], 12)
        self.assertEqual(message["detectorCandidates"], 4)
        self.assertEqual(message["processingErrors"], 2)
        self.assertIn("filtro sintético", message["lastProcessingError"])

    def test_default_ui_hides_internal_data_until_debug_mode(self):
        root = Path(__file__).resolve().parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        css = (root / "static" / "styles.css").read_text(encoding="utf-8")
        js = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="debugModeToggleButton"', html)
        self.assertIn('id="debugSourceStatus"', html)
        self.assertIn('.debug-only{display:none!important}', css)
        self.assertIn('body.debug-mode .network-rail-panel', css)
        self.assertIn('document.body.classList.toggle("debug-mode", state.debugMode)', js)
        self.assertIn('(state.debugMode ? (state.monitor.picks || []) : [])', js)


    def test_empty_fdsn_cycle_increases_archive_lag_and_explains_why(self):
        class StopAfterOneCycle:
            def __init__(self):
                self.stopped = False
            def is_set(self):
                return self.stopped
            def wait(self, _seconds):
                self.stopped = True
                return True

        output = queue.Queue()
        worker = _AutomaticMonitorWorker(output, settings={
            "seedlinkEnabled": False,
            "fdsnPollIntervalSeconds": 60,
            "fdsnWindowSeconds": 180,
            "fdsnDelaySeconds": 60,
        })
        worker.stations = [self._station("AAA"), self._station("BBB")]
        worker.stop_event = StopAfterOneCycle()

        class EmptyResponse:
            status_code = 204
            content = b""
            text = ""

        fake_obspy = types.ModuleType("obspy")
        fake_obspy.read = lambda *args, **kwargs: None
        fake_obspy.UTCDateTime = lambda value: value
        with patch.dict("sys.modules", {"obspy": fake_obspy}):
            with patch("app.requests.post", return_value=EmptyResponse()):
                with patch("app.requests.get", return_value=EmptyResponse()):
                    worker._run_fdsn_fallback()

        messages = []
        while not output.empty():
            messages.append(output.get_nowait())
        cycles = [row for row in messages if row.get("type") == "cycle"]
        self.assertEqual(len(cycles), 1)
        self.assertEqual(cycles[0]["status"], "sin_datos")
        self.assertEqual(cycles[0]["archiveDelaySeconds"], 60)
        self.assertEqual(cycles[0]["nextArchiveDelaySeconds"], 90)
        self.assertIn("no equivale a ausencia de actividad sísmica", cycles[0]["message"])
        self.assertGreater(cycles[0]["emptyBatches"], 0)

    def test_fdsn_empty_post_is_retried_as_get_and_processes_returned_traces(self):
        class StopAfterOneCycle:
            def __init__(self):
                self.stopped = False
            def is_set(self):
                return self.stopped
            def wait(self, _seconds):
                self.stopped = True
                return True

        class FakeStats:
            network = "CX"
            station = "AAA"
            location = "00"
            channel = "HHZ"
            npts = 100
            sampling_rate = 10.0
            starttime = "2026-12-08T00:00:00Z"
            endtime = "2026-12-08T00:00:09.9Z"

        class FakeTrace:
            stats = FakeStats()
            data = [1.0] * 100

        class FakeStream(list):
            def trim(self, **_kwargs):
                return self

        output = queue.Queue()
        worker = _AutomaticMonitorWorker(output, settings={
            "seedlinkEnabled": False, "fdsnPollIntervalSeconds": 60,
            "fdsnWindowSeconds": 180, "fdsnDelaySeconds": 60,
        })
        worker.stations = [self._station("AAA"), self._station("BBB")]
        worker.stop_event = StopAfterOneCycle()
        processed = []
        worker._process_trace = lambda trace: processed.append(trace)

        class EmptyResponse:
            status_code = 204
            content = b""
            text = ""

        class DataResponse:
            status_code = 200
            content = b"fake-miniSEED"
            text = ""

        fake_obspy = types.ModuleType("obspy")
        fake_obspy.read = lambda *args, **kwargs: FakeStream([FakeTrace()])
        fake_obspy.UTCDateTime = lambda value: value
        with patch.dict("sys.modules", {"obspy": fake_obspy}):
            with patch("app.requests.post", return_value=EmptyResponse()):
                with patch("app.requests.get", return_value=DataResponse()):
                    worker._run_fdsn_fallback()

        cycles = []
        while not output.empty():
            message = output.get_nowait()
            if message.get("type") == "cycle":
                cycles.append(message)
        self.assertEqual(len(cycles), 1)
        self.assertEqual(cycles[0]["status"], "ok")
        self.assertEqual(cycles[0]["traceCount"], 2)
        self.assertEqual(len(processed), 2)
        self.assertEqual(cycles[0]["sourceTraceCounts"]["GET individual"], 2)


if __name__ == "__main__":
    unittest.main()
