"""Check that restoring same-hue strokes leaves the printed color alone."""

from pathlib import Path
import sys
import unittest

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_pen_geometry import _continues_as_colored_rule
from ocr_precision_geometry import crosses_colored_page_edge, refine_printed_word
from ocr_v2 import (
    Word, _color_mask, _coverage, _has_reversed_color_print, _on_band_strokes,
    _restore_clipped_highlight, _sample_word, _word_box_inside_paint_band,
)


class PrintedOverlayTests(unittest.TestCase):
    def setUp(self):
        self.band = np.zeros((64, 340), np.uint8)
        self.band[13:49, 8:332] = 1
        self.lab = np.full((64, 340, 3), (234, 128, 128), dtype=np.uint8)
        self.lab[self.band != 0] = (200, 118, 111)

    def test_unmarked_band_stays_blank(self):
        restored = _on_band_strokes(self.lab, self.band, self.band, 32)
        self.assertIsNotNone(restored)
        self.assertEqual(int(restored.sum()), 0)

    def test_stronger_same_hue_bridges_letter_ink(self):
        self.lab[19:39, 97:162] = (180, 120, 98)
        self.lab[22:36, 121:125] = (108, 123, 117)
        restored = _on_band_strokes(self.lab, self.band, self.band, 32)
        self.assertGreater(int(restored[23:35, 121:125].sum()), 35)
        self.assertEqual(int(restored[:, :90].sum()), 0)
        self.assertEqual(int(restored[:, 170:].sum()), 0)

    def test_dark_chromatic_paint_requires_lightness_and_local_support(self):
        self.lab[18:43, 83:152] = (159, 115, 94)
        self.lab[18:43, 211:269] = (90, 115, 94)
        restored = _on_band_strokes(self.lab, self.band, self.band, 32)
        self.assertGreater(int(restored[22:36, 89:146].sum()), 650)
        self.assertEqual(int(restored[:, 205:].sum()), 0)

    def test_single_interior_paint_band_tightens_tall_word_box(self):
        mask = np.zeros((50, 35), np.uint8)
        polygon = np.float32([[3, 2], [30, 2], [30, 42], [3, 42]])
        mask[17:32, 3:31] = 1
        refined = _word_box_inside_paint_band(mask, polygon)
        self.assertGreater(refined[:, 1].min(), 12)
        self.assertLess(refined[:, 1].max(), 36)
        np.testing.assert_array_equal(refined[:, 0], polygon[:, 0])
        mask[3:9, 3:31] = 1
        np.testing.assert_array_equal(_word_box_inside_paint_band(mask, polygon), polygon)

    def test_neutral_patch_is_not_paint_against_tinted_paper(self):
        lab = np.full((64, 120, 3), (210, 128, 128), np.uint8)
        lab[24:43, 30:90] = (213, 110, 175)
        tiles = np.full((3, 2, 3), (210, 116, 151), np.float32)
        mask, _ = _color_mask(None, lab=lab, tiles=tiles)
        self.assertFalse(mask[:20].any())
        self.assertTrue(mask[32:38, 40:80].all())

    def test_reversed_type_on_color_is_not_highlighted_print(self):
        polygon = np.float32([[10, 10], [75, 10], [75, 48], [10, 48]])
        lab = np.full((60, 90, 3), (150, 187, 167), np.uint8)
        lab[15:39, 31:40] = (242, 128, 128)
        self.assertTrue(_has_reversed_color_print(lab, polygon))
        lab[:] = (230, 112, 178)
        lab[15:39, 31:40] = (60, 126, 124)
        self.assertFalse(_has_reversed_color_print(lab, polygon))

    def test_restore_chromatic_stripe_with_clean_shoulder(self):
        lab = np.full((92, 144, 3), (211, 128, 128), np.uint8)
        coarse = np.zeros(lab.shape[:2], np.uint8)
        coarse[33:73, 12:132] = 1
        lab[coarse == 1] = (218, 108, 177)
        gray = np.full(coarse.shape, 210, np.uint8)
        gray[39:51, 24:120:5] = 33
        polygon = np.float32([[16, 31], [127, 31], [127, 57], [16, 57]])
        word = Word('broad', 0, polygon, .999)
        filtered = np.zeros_like(coarse)
        filtered[40:50, 37:76] = 1
        _restore_clipped_highlight(filtered, coarse, lab, gray, [word])
        self.assertGreater(_coverage(filtered, word)[0], .9)
        self.assertFalse(filtered[58:].any())

    def test_thin_rule_must_continue_well_past_the_word(self):
        image = np.full((120, 300, 3), 245, np.uint8)
        polygon = np.float32([[95, 34], [195, 34], [195, 66], [95, 66]])
        red = (82, 80, 157)
        image[64:66, 65:224] = red
        self.assertFalse(_continues_as_colored_rule(image, polygon))
        image[64:66, 15:280] = red
        self.assertTrue(_continues_as_colored_rule(image, polygon))

    def test_box_uses_the_painted_glyph_row(self):
        image = np.full((90, 190, 3), 245, np.uint8)
        mask = np.zeros(image.shape[:2], np.uint8)
        mask[47:70, 25:155] = 1
        image[mask != 0] = (83, 241, 248)
        for y in (35, 65):
            cv2.putText(image, 'Dense', (33, y), cv2.FONT_HERSHEY_SIMPLEX, .9, (22, 22, 22), 2)
        box = np.float32([[30, 15], [129, 15], [129, 70], [30, 70]])
        refined = refine_printed_word(image, mask, box, sample_word=_sample_word)
        self.assertGreater(refined[:, 1].min(), 42)
        self.assertGreater(refined[:, 1].max(), 60)

    def test_narrow_paper_edge_differs_from_a_highlighter_swath(self):
        lab = np.full((110, 140, 3), (229, 128, 128), np.uint8)
        box = np.float32([[60, 43], [71, 43], [71, 72], [60, 72]])
        lab[:, :65] = (116, 146, 158)
        self.assertTrue(crosses_colored_page_edge(lab, box, sample_word=_sample_word))
        lab[:] = (229, 128, 128)
        lab[41:71, :66] = (226, 107, 172)
        self.assertFalse(crosses_colored_page_edge(lab, box, sample_word=_sample_word))


if __name__ == '__main__':
    unittest.main()
