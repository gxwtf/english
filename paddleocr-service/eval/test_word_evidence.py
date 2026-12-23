"""Visual evidence gates for punctuation, diacritics, and missing whitespace."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

import cv2 as cv
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ocr_latin_review import Glyph, _anchored_proposal
from ocr_latin_shapes import _crossbar, restore_apostrophe, upper_ring
from ocr_tight_pairs import _apply, _boundaries, _confirmed, _visible_seam


class WordEvidenceTests(unittest.TestCase):
    def test_only_out_of_dictionary_pairs(self):
        vocabulary = {'side': 74, 'walk': 55, 'bush': 66, 'sidewalk': 12, 'common': 91, 'ly': 99}
        self.assertEqual(_boundaries('bushwalk', vocabulary), [4])
        for text in ('sidewalk', 'commonly', 'Commonly', 'bush-way', 'unknown'):
            self.assertEqual(_boundaries(text, vocabulary), [])

    def test_gap_must_match_character_position_and_visual_rereads(self):
        page = np.full((80, 230), 251, np.uint8)
        for i in range(8):
            x = 6 + 25*i + 15*(i >= 4)
            page[14:66, x:x+21] = 10
        self.assertIsNone(_visible_seam(page, 'bushwalk', [2]))
        cut = _visible_seam(page, 'bushwalk', [4])
        self.assertEqual(cut[0], 4)
        reads = [('bush', .99)] * 3 + [('walk', .99)] * 3 + [('bush walk', .98)] * 3
        self.assertTrue(_confirmed('bushwalk', 4, False, reads))
        reads[1] = ('busy', .99)
        self.assertFalse(_confirmed('bushwalk', 4, True, reads))
        self.assertFalse(_confirmed('bushwalk', 4, True, reads[:-1]))

    def test_group_references_and_ink_are_preserved(self):
        word = dict(text='nearside', id='w2', decision='auto', polygon=[[0, 1], [80, 5], [80, 24], [0, 20]])
        result = dict(words=[dict(id='w1', text='the'), word], phrases=[dict(wordIds=['w1', 'w2'])])
        _apply(result, {'w2': (4, .5)})
        self.assertEqual([w['text'] for w in result['words']], ['the', 'near', 'side'])
        self.assertEqual(result['phrases'], [dict(wordIds=['w1', 'w2-left', 'w2-right'])])
        self.assertEqual(result['words'][1]['polygon'][1], result['words'][2]['polygon'][0])

    def test_anchor_column_accounts_for_horizontal_stretch(self):
        accented = ('café', .99, [.99]*4, [12., 48., 72., 106.])
        self.assertEqual(_anchored_proposal('cafe', [accented]*2, [(7., 2.)]*2, [60.], 24.), 'café')
        self.assertIsNone(_anchored_proposal('cafe', [accented]*2, [(7., 1.)]*2, [60.], 24.))

    def test_stroke_crosses_both_sides_of_stem(self):
        glyph = Glyph(5, 5, 29, 40, 100)
        ink = np.zeros((60, 46), np.uint8)
        ink[5:45, 12:17] = 1
        ink[40:45, 12:33] = 1
        self.assertFalse(_crossbar(ink, glyph))
        cv.line(ink, (6, 30), (25, 16), 1, 2)
        self.assertTrue(_crossbar(ink, glyph))

    def test_capital_needs_two_counters(self):
        glyph = Glyph(12, 6, 36, 51, 199)
        ink = np.zeros((64, 60), np.uint8)
        cv.polylines(ink, [np.int32([(14, 55), (30, 19), (46, 55)])], False, 1, 3)
        cv.line(ink, (20, 44), (40, 44), 1, 3)
        self.assertFalse(upper_ring(ink, glyph))
        cv.circle(ink, (30, 11), 5, 1, 2)
        self.assertTrue(upper_ring(ink, glyph))

    def test_apostrophe_slant_is_not_curvature(self):
        strip = SimpleNamespace(height=40, bounds=np.float32([[0, 0], [135, 0]]))
        for curved in (False, True):
            pixels = np.full((64, 135), 239, np.uint8)
            for y in range(14):
                x = round(80 - .15*y + (3*np.sin(y*np.pi/13) if curved else 0))
                pixels[13+y, x:x+4] = 25
            strip.pixels = pixels
            self.assertEqual(restore_apostrophe(strip, "she'd"), "she’d" if curved else "she'd")
