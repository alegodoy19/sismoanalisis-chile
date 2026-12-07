import unittest
from unittest.mock import patch

from csn_wphase import (
    parse_catalog_html,
    parse_detail_html,
    lookup_csn_mww,
    _haversine_km,
)


class CsnWphaseCatalogTests(unittest.TestCase):
    def test_parse_catalog_row_and_detail_link(self):
        html = '''<table><tr><th>Fecha</th><th>Lat</th><th>Lon</th><th>Mag</th><th>Prof</th><th>Detalle</th></tr>
        <tr><td><a href="/focalmechanism/detail/123">2026-07-24 23:10:31</a></td>
        <td>-35.10</td><td>-72.20</td><td>5.7</td><td>30</td><td><a href="/img.svg">Image</a></td></tr></table>'''
        rows = parse_catalog_html(html)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["originTime"], "2026-07-24T23:10:31Z")
        self.assertAlmostEqual(rows[0]["latitude"], -35.10)
        self.assertTrue(rows[0]["detailUrl"].endswith("/focalmechanism/detail/123"))

    def test_latest_detail_solution_is_used(self):
        html = '''<table>
        <tr><th>Tiempo de creación</th><th>N1</th><th>N2</th><th>N3</th><th>N4</th><th>N5</th><th>N6</th><th>Lat.</th><th>Lon.</th><th>Prof.</th><th>Mw</th><th>Mecanismo</th></tr>
        <tr><td>2026-07-24 23:47:01</td><td>317</td><td>70</td><td>59</td><td>197</td><td>36</td><td>145</td><td>-57.30</td><td>-67.81</td><td>9.5</td><td>5.5</td><td>image</td></tr>
        <tr><td>2026-07-25 00:17:13</td><td>317</td><td>70</td><td>59</td><td>197</td><td>36</td><td>145</td><td>-57.30</td><td>-67.81</td><td>9.5</td><td>5.6</td><td>image</td></tr>
        </table>'''
        result = parse_detail_html(html)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["value"], 5.6)
        self.assertEqual(result["solutionCreatedUTC"], "2026-07-25T00:17:13Z")

    def test_haversine_zero_and_known_distance(self):
        self.assertAlmostEqual(_haversine_km(-33.45, -70.66, -33.45, -70.66), 0.0, places=6)
        self.assertGreater(_haversine_km(-33.45, -70.66, -34.0, -71.0), 50)
        self.assertLess(_haversine_km(-33.45, -70.66, -34.0, -71.0), 100)

    @patch("csn_wphase._get_detail")
    @patch("csn_wphase._get_catalog")
    def test_match_requires_both_time_and_distance(self, catalog, detail):
        catalog.return_value = ([{
            "originTime": "2026-07-24T23:10:31Z", "latitude": -35.10,
            "longitude": -72.20, "catalogMagnitude": 5.7, "depthKm": 30,
            "detailUrl": "https://www.csn.uchile.cl/focalmechanism/detail/123",
        }], "2026-07-25T00:00:00Z", None)
        detail.return_value = ({
            "solutionCreatedUTC": "2026-07-25T00:17:13Z",
            "centroidLatitude": -35.12, "centroidLongitude": -72.18,
            "centroidDepthKm": 28.0, "value": 5.6,
        }, None)
        match = lookup_csn_mww("2026-07-24T23:11:00Z", -35.11, -72.19)
        self.assertEqual(match["status"], "catalog_match")
        self.assertAlmostEqual(match["value"], 5.6)
        self.assertEqual(match["type"], "Mww")

        far = lookup_csn_mww("2026-07-24T23:11:00Z", -40.0, -75.0)
        self.assertEqual(far["status"], "not_found")
        self.assertIsNone(far["value"])

    @patch("csn_wphase._get_catalog")
    def test_unavailable_catalog_never_fabricates_mww(self, catalog):
        catalog.return_value = ([], None, "timeout")
        result = lookup_csn_mww("2026-07-24T23:11:00Z", -35.1, -72.2)
        self.assertEqual(result["status"], "source_unavailable")
        self.assertIsNone(result["value"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
