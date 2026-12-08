import queue
import unittest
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


if __name__ == "__main__":
    unittest.main()
