"""Printed strokes must be distinguishable from serifs, italics and t crossbars."""
from pathlib import Path
import sys
import unittest

import cv2 as cv
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_latin_review import Glyph, _narrow_dots
from ocr_latin_shapes import _crossbar, _separate_ascender


def box(image):
    x, y, w, h = cv.boundingRect(image)
    return Glyph(x, y, w, h, cv.countNonZero(image))


class AccentShapesTest(unittest.TestCase):
    def test_dots_can_flank_a_narrow_stem_but_must_be_paired(self):
        stem = Glyph(31, 23, 5, 28, 140)
        dots = [Glyph(x, 12, 5, 6, 27) for x in (25, 37)]
        self.assertTrue(_narrow_dots(stem, dots, 40))
        self.assertFalse(_narrow_dots(stem, [Glyph(31, 12, 5, 6, 30)], 40))
        self.assertFalse(_narrow_dots(stem, dots[:1] + [Glyph(37, 8, 5, 6, 27)], 40))
        self.assertFalse(_narrow_dots(stem, dots + [Glyph(31, 12, 5, 6, 30)], 40))

    def test_a_diagonal_on_a_vertical_stem_is_not_a_horizontal_bar(self):
        pixels = np.zeros((55, 42), np.uint8)
        pixels[2:50, 11:16] = 1
        pixels[45:50, 11:38] = 1
        self.assertFalse(_crossbar(pixels, box(pixels)))
        cv.line(pixels, (5, 29), (28, 17), 1, 3)
        self.assertTrue(_crossbar(pixels, box(pixels), 'E'))
        pixels[2:6, 11:38] = 1
        self.assertFalse(_crossbar(pixels, box(pixels), 'E'))

    def test_printed_t_keeps_its_curved_foot_even_with_noise_on_the_left(self):
        pixels = np.zeros((48, 28), np.uint8)
        for tilt in (0, 6):
            pixels.fill(0)
            cv.line(pixels, (13 + tilt, 3), (12, 41), 1, 4)
            pixels[12:15, 6:24] = 1
            pixels[23:27, 8:14] = 1
            pixels[39:43, 11:24] = 1
            self.assertFalse(_crossbar(pixels, box(pixels), 't'))

    def test_merged_stem_only_separates_when_alignment_is_one_glyph_short(self):
        pixels = np.zeros((54, 64), np.uint8)
        pixels[2:42, 8:13] = 1
        cv.line(pixels, (3, 26), (18, 16), 1, 2)
        cv.line(pixels, (18, 16), (29, 40), 1, 3)
        cv.line(pixels, (40, 16), (26, 49), 1, 3)
        body = [box(pixels)]
        self.assertEqual(_separate_ascender(pixels, body, 't', 40), body)
        self.assertEqual(_separate_ascender(pixels, body, 'tyr', 40), body)
        pair = _separate_ascender(pixels, body, 'ty', 40)
        self.assertEqual(len(pair), 2)
        self.assertLess(pair[0].top, pair[1].top)
        self.assertTrue(_crossbar(pixels, pair[0], 't'))


if __name__ == '__main__':
    unittest.main()
