"""Equivalence of the bounded-memory LAB path and the original mask definitions."""
from pathlib import Path
import sys
import unittest

import cv2 as cv
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_marker_geometry import marker_color
from ocr_v2 import _PaperEstimate, _color_mask, _local_highlight_evidence, _paper_tiles


class ColorEvidenceTest(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(5506)
        self.lab = rng.integers(0, 256, (293, 1107, 3), np.uint8)
        self.lab[:, :, 1:] = rng.integers(103, 151, self.lab[:, :, 1:].shape, np.uint8)

    def test_hue_lookup_preserves_thresholds_on_unpacked_and_strided_samples(self):
        for image in (self.lab, self.lab[::4, ::4]):
            h, s, v = cv.split(cv.cvtColor(image, cv.COLOR_BGR2HSV))
            vivid = (s >= 55) & (v >= 116)
            yellow = vivid & (h >= 20) & (h <= 39)
            green = vivid & (h >= 42) & (h <= 87)
            pink = vivid & (h >= 143) & (h <= 176) & (image[:, :, 0].astype(int) - image[:, :, 1] >= 8)
            np.testing.assert_array_equal(marker_color(image), yellow + 2*green + 3*pink)

    def test_paper_channel_distance_for_even_and_uneven_light(self):
        for uneven in (False, True):
            lab = self.lab.copy()
            if uneven:
                lab[:160, :, 0] //= 3
            tiles = _paper_tiles(lab, 160)
            mask, varying = _color_mask(None, lab=lab, tiles=tiles)
            self.assertEqual(varying, uneven)
            if uneven:
                paper = _paper_tiles(lab, 96)
            else:
                page = np.median(tiles.reshape(-1, 3), axis=0)
                paper = np.clip(tiles, page - 5, page + 5)
            local = cv.resize(paper, lab.shape[1::-1], interpolation=cv.INTER_LINEAR)
            shift = lab[:, :, 1:] - local[:, :, 1:]
            absolute = lab[:, :, 1:].astype(np.float32) - 128
            distance = cv.magnitude(*cv.split(shift))
            color = cv.magnitude(*cv.split(absolute))
            ref = (distance >= 5.5) & (color >= 4) & (lab[:, :, 0] >= 95)
            if uneven:
                vivid = (distance >= 15) & (color >= 17)
                light = lab[:, :, 0]
                luma = local[:, :, 0]
                bright = (light >= .82*luma) | (vivid & (luma >= 230) & (light >= .70*luma))
                ref &= (distance >= 8.5) & bright & ((shift * absolute).sum(axis=2) > 0)
            np.testing.assert_array_equal(mask, cv.medianBlur(ref.astype(np.uint8), 3))

    def test_scale_reuse_keeps_offset_mask_and_edge_rows_independent(self):
        lab = self.lab
        estimate = _PaperEstimate(lab)
        scale = 1050 / lab.shape[1]
        small = cv.resize(lab, None, fx=scale, fy=scale, interpolation=cv.INTER_AREA).astype(np.float32)
        weights = (small[:, :, 0:1] / 255) ** 4
        for height in (17, 18, 42, 17):
            mask = np.uint8(lab[:, :, 0] > 4 * height)
            actual, strong = _local_highlight_evidence(lab, mask, height, estimate)
            radius = max(2, round(.22 * height * scale))
            window = (3, 2*radius + 1)
            paper = cv.blur(small[:, :, 1:] * weights, window)
            paper /= np.maximum(cv.blur(weights, window)[:, :, None], 1e-4)
            paper = cv.resize(paper, mask.shape[::-1])
            offset = round(1.15 * height)
            rows = np.arange(mask.shape[0])
            top = lab[:, :, 1:] - paper[np.maximum(rows - offset, 0)]
            bottom = lab[:, :, 1:] - paper[np.minimum(rows + offset, mask.shape[0]-1)]
            distance = np.minimum(cv.magnitude(*cv.split(top)), cv.magnitude(*cv.split(bottom)))
            same = (top * bottom).sum(axis=2) > 0
            np.testing.assert_array_equal(actual, mask & cv.medianBlur(np.uint8(same & (distance >= 8)), 3))
            ref = same & (distance >= 17) & (lab[:, :, 0] >= 95)
            np.testing.assert_array_equal(strong, cv.medianBlur(np.uint8(ref), 3))


if __name__ == '__main__':
    unittest.main()
