"""Smoke checks for real thesis functions, no YOLO weights or SQL required."""
import unittest
import numpy as np

from analysis_module import calculate_severity_level, resize_mask_to_image


class ModelIndependentTests(unittest.TestCase):
    def test_tile_damage_threshold(self):
        self.assertEqual(calculate_severity_level(2, 12.0)[0], 3)
        self.assertLess(calculate_severity_level(2, 7.4)[0], 3)

    def test_mask_resize_returns_original_dimensions_binary(self):
        source = np.array([[1, 0], [0, 1]], dtype=np.float32)
        mask = resize_mask_to_image(source, 10, 12)
        self.assertEqual(mask.shape, (10, 12))
        self.assertTrue(set(np.unique(mask)).issubset({0, 1}))

if __name__ == "__main__":
    unittest.main()
