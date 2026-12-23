"""Protect ordinary hyphens when rereading highlighted en dashes."""

from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_inline_dashes import repair_inline_dashes


class InlineDashTests(unittest.TestCase):
    def read(self, stroke, *, ascenders=False, right_paint=13, text='left-side'):
        gray = np.full((40, 115), 246, np.uint8)
        positions = [8, 20, 32, 45, 58, 72, 84, 95, 107]
        for index, center in enumerate(positions):
            if index == 4:
                continue
            height = 22 if ascenders and index in (0, 2, 3, 5) else 15
            gray[31 - height:31, center - 5:center + 5] = 30
        left, right = stroke
        gray[22:24, left:right] = 30
        mark = np.ones_like(gray)
        mark[:, right + right_paint:right + 13] = 0
        outcome, columns, confidence = repair_inline_dashes(
            gray, mark, None, text, positions, [.96] * len(text), sample_word=lambda image, *args, **kwargs: image,
        )
        self.assertEqual(columns, positions)
        self.assertEqual(confidence, [.96] * len(text))
        return outcome

    def test_stroke_touching_a_printed_letter(self):
        self.assertEqual(self.read((51, 68)), 'left–side')

    def test_tall_ascenders_do_not_define_body_height(self):
        self.assertEqual(self.read((51, 66), ascenders=True), 'left–side')

    def test_paint_width_is_discretized_to_pixels(self):
        self.assertEqual(self.read((51, 66), right_paint=9, text='left—side'), 'left–side')
        self.assertEqual(self.read((51, 66), right_paint=4, text='left—side'), 'left—side')

    def test_normal_hyphen_and_em_dash_keep_their_chars(self):
        self.assertEqual(self.read((55, 62)), 'left-side')
        self.assertEqual(self.read((55, 68)), 'left-side')
        self.assertEqual(self.read((47, 71), text='left—side'), 'left—side')


if __name__ == '__main__':
    unittest.main()
