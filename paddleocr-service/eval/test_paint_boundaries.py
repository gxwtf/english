"""Regressions for words at a color transition and the end of a pen stroke."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_painted_word_rows import merge_painted_words
from ocr_pen_geometry import printed_red_word
from ocr_v2 import Word, _coverage, _restore_offset_strokes, _split_visible_gaps


def box(x, right):
    return np.float32([[x, 10], [right, 10], [right, 34], [x, 34]])


class PaintBoundaryTests(unittest.TestCase):
    def test_revisit_cannot_absorb_unpainted_neighbor(self):
        mask = np.zeros((50, 125), np.uint8)
        mask[:, 35:] = 1
        for names in (('in', 'January'), ('flowers', 'by')):
            if len(names[0]) > len(names[1]):
                mask = mask[:, ::-1].copy()
                parts = [box(5, 85), box(92, 115)]
            else:
                parts = [box(5, 27), box(35, 115)]
            words = [Word(name, 1, polygon, .98) for name, polygon in zip(names, parts)]
            changes = merge_painted_words(words, [(''.join(names), .999, box(5, 115))], mask, Word,
                                          coverage=_coverage)
            self.assertEqual(changes, 0)
            self.assertEqual([word.text for word in words], list(names))

    def test_missing_sentence_space_needs_an_ink_gap_and_paint_edge(self):
        text = 'end.Spring'
        columns = [0, 2, 4, 6, 10, 12, 14, 16, 18, 20]
        mask = np.zeros((44, 240), np.uint8)
        mask[:, 99:] = 1
        gray = np.full_like(mask, 245)
        for column in columns:
            gray[15:30, 10 * column + 4:10 * column + 15] = 20
        polygon = box(0, 220)
        self.assertEqual(_split_visible_gaps(gray, mask, polygon, text, columns), [4])
        self.assertFalse(_split_visible_gaps(gray, np.ones_like(mask), polygon, text, columns))
        for intact in ('end.spring', 'U.S.A', 'US.A.B'):
            self.assertFalse(_split_visible_gaps(gray, mask, polygon, intact, columns[:len(intact)]))
        gray[15:30, 65:109] = 20
        self.assertFalse(_split_visible_gaps(gray, mask, polygon, text, columns))

    def test_displaced_stroke_needs_both_bridges_and_no_ink_veto(self):
        words = [Word(text, 3, p, .98, outline=p) for text, p in
                 [('take', box(5, 44)), ('care', box(49, 90)), ('in', box(96, 119))]]
        mask = np.zeros((50, 130), np.uint8)
        mask[10:34, 2:96] = 1
        mask[25:34, 96:122] = 1

        def check(excluded):
            items = [dict(decision='auto' if i < 2 else 'reject', ocrConfidence=.98,
                          highlightWidth=.95, highlightDensity=.85 if i < 2 else .26)
                     for i in range(3)]
            _restore_offset_strokes(mask, words, items, excluded, [2])
            return items[-1]['decision']

        self.assertEqual(check({2}), 'reject')
        self.assertEqual(check(set()), 'auto')
        mask[:, 45:49] = 0
        self.assertEqual(check(set()), 'reject')

    def test_red_print_and_tinted_paper(self):
        mass = np.zeros((28, 40), np.uint8)
        mass[:, ::3] = 1
        green = np.zeros_like(mass)
        for pigment, expected in ((mass, True), (np.ones_like(mass), False)):
            with patch('ocr_pen_geometry._rectify', side_effect=[
                    (mass, green, 28, 0), (pigment, mass, 28, 0)] * 2):
                image = np.full((48, 80, 3), 240, np.uint8)
                self.assertTrue(printed_red_word(image, box(10, 50)))
                self.assertEqual(printed_red_word(image, box(10, 50), strong_highlight=True), expected)


if __name__ == '__main__':
    unittest.main()
