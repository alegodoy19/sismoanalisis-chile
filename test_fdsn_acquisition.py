import unittest
from unittest.mock import patch


from app import (
    _build_fdsn_bulk_batches,
    _fetch_fdsn_get_fallback,
    _parse_fdsn_availability,
    _query_fdsn_availability,
)


class FakeResponse:
    def __init__(self, status_code=200, content=b"", text=""):
        self.status_code = status_code
        self.content = content
        self.text = text


class FDSNAcquisitionTests(unittest.TestCase):
    def station(self, code="AAA"):
        return {
            "network": "CX", "station": code,
            "channels": [
                {"channel": "HHZ", "location": "00"},
                {"channel": "HHN", "location": "00"},
                {"channel": "HHE", "location": "00"},
                {"channel": "BHZ", "location": "10"},
            ],
        }

    def test_bulk_request_retains_station_selection_for_get_fallback(self):
        station = self.station()
        batches = _build_fdsn_bulk_batches([station], "2026-12-08T00:00:00Z", "2026-12-08T00:03:00Z")
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["stationIds"], ["CX.AAA"])
        self.assertEqual(batches[0]["stationSelections"], [station])
        self.assertIn("CX AAA 00 HHE", batches[0]["body"])
        self.assertIn("CX AAA 10 BHZ", batches[0]["body"])
        self.assertTrue(batches[0]["body"].endswith("\n"))

    def test_get_fallback_queries_each_station_and_location_group(self):
        station = self.station()
        response = FakeResponse(200, b"miniseed")
        with patch("app.requests.get", return_value=response) as mocked:
            payloads, errors = _fetch_fdsn_get_fallback(
                [station], "2026-12-08T00:00:00Z", "2026-12-08T00:03:00Z"
            )
        self.assertEqual(len(payloads), 2)
        self.assertEqual(errors, [])
        self.assertEqual(mocked.call_count, 2)
        params = mocked.call_args_list[0].kwargs["params"]
        self.assertEqual(params["network"], "CX")
        self.assertEqual(params["station"], "AAA")
        self.assertIn(params["location"], {"00", "10"})

    def test_get_fallback_preserves_empty_response_without_fabricating_data(self):
        with patch("app.requests.get", return_value=FakeResponse(204)):
            payloads, errors = _fetch_fdsn_get_fallback(
                [self.station()], "2026-12-08T00:00:00Z", "2026-12-08T00:03:00Z"
            )
        self.assertEqual(payloads, [])
        self.assertEqual(errors, [])

    def test_availability_parser_extracts_real_timespan_rows(self):
        text = (
            "#Network|Station|Location|Channel|Earliest|Latest|Quality|SampleRate\n"
            "CX|AAA|00|HHZ|2026-12-08T00:00:00|2026-12-08T00:03:00|D|100.0\n"
        )
        spans = _parse_fdsn_availability(text)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["network"], "CX")
        self.assertEqual(spans[0]["end"], "2026-12-08T00:03:00")

    def test_availability_query_handles_http_204_as_empty_coverage(self):
        with patch("app.requests.get", return_value=FakeResponse(204)) as mocked, \
             patch("app.requests.post") as post_mock:
            result = _query_fdsn_availability(
                [self.station()], "2026-12-08T00:00:00Z", "2026-12-08T00:03:00Z"
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["spanCount"], 0)
        self.assertEqual(mocked.call_count, 2)
        self.assertFalse(post_mock.called)
        self.assertEqual(mocked.call_args.kwargs["params"]["format"], "text")


if __name__ == "__main__":
    unittest.main()
