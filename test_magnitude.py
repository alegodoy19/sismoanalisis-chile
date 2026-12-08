import math
import unittest

from magnitude import (
    estimate_ml,
    aggregate_brune_results,
    select_magnitude_branch,
    _fft_displacement_spectrum,
    select_preferred_magnitude,
    WOOD_ANDERSON,
)


class MagnitudeMethodTests(unittest.TestCase):
    def test_wood_anderson_uses_canonical_single_zero_response(self):
        self.assertEqual(WOOD_ANDERSON["zeros"], [0j])
        self.assertEqual(WOOD_ANDERSON["sensitivity"], 2080.0)

    def test_csn_reference_amplitude_at_100km(self):
        rows = [
            {"network": "XX", "station": f"S{i}", "amplitudeMm": 0.001,
             "epicentralDistanceKm": 100.0, "hypocentralDistanceKm": 100.0}
            for i in range(3)
        ]
        result = estimate_ml(rows)
        self.assertAlmostEqual(result["value"], 0.0, places=2)
        self.assertEqual(result["stationsUsed"], 3)

    def test_one_mm_at_100km_is_ml_three(self):
        rows = [
            {"network": "XX", "station": f"S{i}", "amplitudeMm": 1.0,
             "epicentralDistanceKm": 100.0, "hypocentralDistanceKm": 100.0}
            for i in range(3)
        ]
        self.assertAlmostEqual(estimate_ml(rows)["value"], 3.0, places=2)

    def test_ml_uses_only_stations_inside_600km_epicentral_cutoff(self):
        rows = [
            {"network": "XX", "station": "A", "amplitudeMm": 1.0,
             "epicentralDistanceKm": 100, "hypocentralDistanceKm": 100},
            {"network": "XX", "station": "B", "amplitudeMm": 1.0,
             "epicentralDistanceKm": 250, "hypocentralDistanceKm": 251},
            {"network": "XX", "station": "C", "amplitudeMm": 1.0,
             "epicentralDistanceKm": 600, "hypocentralDistanceKm": 600},
        ]
        result = estimate_ml(rows)
        self.assertEqual(result["status"], "preliminary_low_confidence")
        self.assertEqual(result["stationsUsed"], 2)
        self.assertTrue(all(row["station"] in {"A", "B"} for row in result["stations"]))

    def test_brune_two_station_result_is_retained_as_low_confidence(self):
        target_mw = 5.1
        moment_nm = 10 ** ((target_mw + 10.7) * 1.5) / 1e7
        result = aggregate_brune_results([
            {"momentNm": moment_nm, "mw": target_mw, "network": "CI", "station": "A"},
            {"momentNm": moment_nm * 1.08, "mw": target_mw + 0.02, "network": "CI", "station": "B"},
        ], minimum_stations=2)
        self.assertIsNotNone(result["value"])
        self.assertEqual(result["stationsUsed"], 2)
        self.assertEqual(result["status"], "preliminary_low_confidence")
        self.assertIn("baja confianza", result["warning"])

    def test_threshold_boundary(self):
        self.assertEqual(select_magnitude_branch(4.49), "ML")
        self.assertEqual(select_magnitude_branch(4.50), "Mw")
        self.assertEqual(select_magnitude_branch(5.2), "Mw")

    def test_brune_network_median_moment(self):
        target_mw = 5.0
        moment_nm = 10 ** ((target_mw + 10.7) * 1.5) / 1e7
        result = aggregate_brune_results([
            {"momentNm": moment_nm, "mw": target_mw} for _ in range(3)
        ])
        self.assertAlmostEqual(result["value"], target_mw, places=2)

    def test_one_sided_displacement_spectrum_scaling(self):
        import numpy as np
        sr = 100.0
        duration = 10.0
        amplitude = 2e-6
        t = np.arange(int(sr * duration)) / sr
        data = amplitude * np.sin(2 * np.pi * 1.0 * t)
        freq, spec = _fft_displacement_spectrum(data, sr)
        index = int(np.argmin(np.abs(freq - 1.0)))
        self.assertAlmostEqual(spec[index], amplitude * duration, delta=amplitude * duration * 0.08)

    def test_preferred_magnitude_never_confuses_brune_and_mww(self):
        self.assertEqual(select_preferred_magnitude(4.49, 4.6, None), "ML")
        self.assertEqual(select_preferred_magnitude(4.50, 4.8, None), "Mw")
        self.assertEqual(select_preferred_magnitude(6.49, 6.7, None), "Mw")
        self.assertIsNone(select_preferred_magnitude(6.50, 7.0, None))
        self.assertEqual(select_preferred_magnitude(6.8, 7.1, 6.9), "Mww")
        self.assertEqual(select_preferred_magnitude(None, None, 6.2), "Mww")


if __name__ == "__main__":
    unittest.main(verbosity=2)
